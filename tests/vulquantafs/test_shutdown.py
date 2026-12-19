import asyncio
import logging
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from vulquantafs.shutdown import Shutdown, wait_for_transfers


def make(timeout=2.0):
    exits: list[int] = []
    return Shutdown(timeout, force_exit=exits.append), exits


class TestOrdering:
    async def test_steps_run_in_order_and_the_report_is_narrated(self, caplog):
        s, _ = make()
        order = []

        def step(name):
            async def run():
                order.append(name)

            return run

        for n in (
            "Waiting for active operations",
            "Flushing pending operations",
            "Closing connections",
        ):
            s.add_step(n, step(n))
        with caplog.at_level(logging.INFO):
            s.handle_signal("SIGINT")
            assert await s.run() is True
        assert order == [
            "Waiting for active operations",
            "Flushing pending operations",
            "Closing connections",
        ]
        text = caplog.text
        for line in (
            "Shutdown signal received (SIGINT).",
            "Stopping incoming connections...",
            "Waiting for active operations...",
            "Flushing pending operations...",
            "Closing connections...",
            "Shutdown completed successfully.",
        ):
            assert line in text

    async def test_one_signal_is_enough_and_does_not_force_exit(self):
        s, exits = make()
        stopped = []
        s.on_request(lambda: stopped.append("listeners"))
        s.handle_signal("SIGTERM")
        assert s.requested.is_set() and stopped == ["listeners"] and exits == []

    async def test_a_second_signal_forces_exit(self):
        s, exits = make()
        s.handle_signal("SIGINT")
        s.handle_signal("SIGINT")
        assert exits == [130]


class TestResilience:
    async def test_a_failing_step_is_reported_and_the_rest_still_run(self, caplog):
        s, _ = make()
        ran = []

        async def boom():
            raise RuntimeError("disk gone")

        async def ok():
            ran.append("later")

        s.add_step("Flushing", boom)
        s.add_step("Closing", ok)
        assert await s.run() is False
        assert ran == ["later"]
        assert "disk gone" in " ".join(s.problems)

    async def test_a_hanging_step_is_bounded_by_the_budget(self):
        s, _ = make(timeout=0.3)
        ran = []

        async def hang():
            await asyncio.sleep(60)

        async def ok():
            ran.append(1)

        s.add_step("Waiting", hang)
        s.add_step("Closing", ok)
        started = time.monotonic()
        assert await s.run() is False
        assert time.monotonic() - started < 2
        # the hanging step is cut off and the next one still gets its share
        assert any("did not finish" in p for p in s.problems)
        assert ran == [1]

    async def test_a_failing_listener_callback_does_not_stop_the_shutdown(self):
        s, _ = make()
        s.on_request(lambda: 1 / 0)
        s.handle_signal()
        assert s.requested.is_set()


class TestTransfers:
    async def test_waits_for_active_transfers_then_returns(self):
        from vulquantafs.utils import activity

        done = asyncio.Event()

        async def upload():
            async with activity.track("upload"):
                await done.wait()

        task = asyncio.create_task(upload())
        await asyncio.sleep(0.05)
        waiter = asyncio.create_task(wait_for_transfers(poll_s=0.05))
        await asyncio.sleep(0.2)
        assert not waiter.done()
        done.set()
        await asyncio.wait_for(waiter, 2)
        await task

    async def test_an_unfinished_transfer_is_cut_by_the_budget(self):
        from vulquantafs.utils import activity

        async def chunks():
            while True:
                yield b"x"
                await asyncio.sleep(0.01)

        stream = activity.tracked_stream("download", chunks())
        await stream.__anext__()  # the download is running
        s, _ = make(timeout=0.3)
        s.add_step("Waiting for active operations", lambda: wait_for_transfers(0.05))
        assert await s.run() is False
        await stream.aclose()
        assert activity.running() == 0

    async def test_a_cancelled_upload_is_not_waited_for(self):
        from vulquantafs.utils import activity

        async def upload():
            async with activity.track("upload"):
                await asyncio.sleep(60)

        task = asyncio.create_task(upload())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(wait_for_transfers(poll_s=0.05), 1)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
class TestRealProcess:
    """A real process receiving one real signal, as docker stop / Ctrl+C do."""

    SCRIPT = textwrap.dedent(
        """
        import asyncio, logging, sys, os, tempfile
        from vulquantafs.shutdown import Shutdown
        from vulquantafs.utils.logger import flush_logging, setup_logging
        setup_logging()
        marker = sys.argv[1]

        async def main():
            s = Shutdown(5)
            async def cleanup():
                await asyncio.sleep(0.2)          # a worker still flushing
                open(marker, "w").write("cleaned")
            s.add_step("Cleaning up resources", cleanup)
            s.install()
            print("ready", flush=True)
            await s.requested.wait()
            await s.run()
            flush_logging()

        asyncio.run(main())
        """
    )

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
    def test_a_single_signal_shuts_down_cleanly(self, tmp_path, sig):
        marker = tmp_path / "marker"
        proc = subprocess.Popen(
            [sys.executable, "-c", self.SCRIPT, str(marker)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=os.getcwd(),
            env={**os.environ, "PYTHONPATH": os.getcwd()},
        )
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        proc.send_signal(sig)
        out, err = proc.communicate(timeout=15)
        assert proc.returncode == 0, err
        assert marker.read_text() == "cleaned"
        assert (
            "Shutdown signal received" in err
            and "Shutdown completed successfully." in err
        )
        assert "Traceback" not in err


async def test_remaining_budget_counts_from_the_first_signal():
    import time

    sd, _ = make(timeout=5.0)
    assert 4.9 < sd.remaining() <= 5.0  # not requested yet: the full budget
    sd.handle_signal("SIGINT")
    sd.requested_at = time.monotonic() - 3.0
    assert 1.5 < sd.remaining() < 2.1


async def test_a_stuck_first_step_leaves_time_for_the_later_ones(monkeypatch):
    import vulquantafs.shutdown as mod

    monkeypatch.setattr(mod, "STEP_RESERVE_S", 0.3)
    sd, _ = make(timeout=1.0)
    ran = []

    async def stuck():
        await asyncio.sleep(10)

    async def flush():
        ran.append("flush")

    async def close():
        ran.append("close")

    sd.add_step("Waiting", stuck)
    sd.add_step("Flushing", flush)
    sd.add_step("Closing", close)
    await sd.run()
    assert ran == ["flush", "close"]


async def test_closing_a_tracked_download_closes_its_source_first():
    from vulquantafs.utils import activity

    closed_while_counted = []

    async def source():
        try:
            while True:
                yield b"x"
        finally:
            closed_while_counted.append(activity.running())

    stream = activity.tracked_stream("download", source())
    await stream.__anext__()
    await stream.aclose()
    assert closed_while_counted == [1]  # source closed before the count dropped
    assert activity.running() == 0
