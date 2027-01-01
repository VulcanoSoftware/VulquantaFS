import asyncio
import json
import time
from typing import Any, List

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from vulquantafs import bandwidth, netproxy, speedtest
from vulquantafs.bandwidth import BandwidthConfig
from vulquantafs.speedtest import Result, SpeedtestError, SpeedtestWorker
from vulquantafs.utils import activity


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    # No test may reach the real server.
    monkeypatch.setattr(speedtest, "SERVER", "http://127.0.0.1:1")
    yield
    bandwidth.UPLOAD.set_mbps(None)
    bandwidth.DOWNLOAD.set_mbps(None)


class Line:
    """The far end of an internet connection of a certain speed."""

    def __init__(self, down_mbps=80.0, up_mbps=40.0):
        self.down, self.up = down_mbps * 125_000, up_mbps * 125_000
        self.status = 200
        self.requests = 0
        self._free = {"down": 0.0, "up": 0.0}

    async def _pass(self, way, rate, size):
        now = time.monotonic()
        self._free[way] = max(self._free[way], now) + size / rate
        await asyncio.sleep(self._free[way] - now)

    async def give(self, request):
        self.requests += 1
        if self.status != 200:
            return web.Response(status=self.status)
        left = int(request.query["bytes"])
        response = web.StreamResponse()
        await response.prepare(request)
        while left > 0:
            size = min(left, 32 * 1024)
            await self._pass("down", self.down, size)
            await response.write(b"\0" * size)
            left -= size
        return response

    async def take(self, request):
        while chunk := await request.content.read(32 * 1024):
            await self._pass("up", self.up, len(chunk))
        return web.Response()


@pytest.fixture
async def line(monkeypatch):
    line = Line()
    app = web.Application(client_max_size=10**9)
    app.router.add_get("/__down", line.give)
    app.router.add_post("/__up", line.take)
    monkeypatch.setattr(speedtest, "PHASE_S", 1.5)
    monkeypatch.setattr(speedtest, "WARMUP_S", 0.5)
    async with Server(app) as server:
        monkeypatch.setattr(speedtest, "SERVER", str(server.make_url("")).rstrip("/"))
        yield line


def worker(tmp_path, **config):
    return SpeedtestWorker(
        BandwidthConfig.from_dict(config or None), str(tmp_path / "speedtest.json")
    )


def saved(tmp_path, age=0.0, **values):
    data = {
        "download_mbps": 50.0,
        "upload_mbps": 10.0,
        "ping_ms": 9.0,
        "measured_at": time.time() - age,
        **values,
    }
    (tmp_path / "speedtest.json").write_text(json.dumps(data))


class TestMeasuring:
    async def test_it_finds_the_speed_of_the_line(self, line):
        result = await speedtest.measure()
        assert result.download_mbps == pytest.approx(80, rel=0.25)
        assert result.upload_mbps == pytest.approx(40, rel=0.25)
        assert 0 <= result.ping_ms < 200

    async def test_its_own_limit_does_not_slow_it_down(self, line):
        bandwidth.DOWNLOAD.set_mbps(1)
        bandwidth.UPLOAD.set_mbps(1)
        result = await speedtest.measure()
        assert result.download_mbps > 50 and result.upload_mbps > 25

    async def test_running_transfers_are_part_of_the_line(self, line):
        async def transfer():
            while True:
                await bandwidth.DOWNLOAD.take(125_000)
                await asyncio.sleep(0.01)  # up to 100 Mbps

        task = asyncio.create_task(transfer())
        try:
            result = await speedtest.measure()
        finally:
            task.cancel()
        assert result.download_mbps > 110

    async def test_it_stops_at_the_data_cap(self, line, monkeypatch):
        monkeypatch.setattr(speedtest, "DOWNLOAD_CAP", 500_000)
        monkeypatch.setattr(speedtest, "UPLOAD_CAP", 500_000)
        started = time.monotonic()
        result = await speedtest.measure()
        assert time.monotonic() - started < 1.5
        assert result.download_mbps > 30 and result.upload_mbps > 10

    @pytest.mark.parametrize("status", [403, 429, 500])
    async def test_a_refusal_is_an_error(self, line, status):
        line.status = status
        with pytest.raises(SpeedtestError, match=str(status)):
            await speedtest.measure()

    async def test_no_connection_is_an_error(self):
        with pytest.raises(SpeedtestError, match="cannot be reached"):
            await speedtest.measure()

    async def test_a_silent_server_does_not_hold_up_the_start(self, line, monkeypatch):
        monkeypatch.setattr(speedtest, "TEST_TIMEOUT_S", 0.2)
        line.down = 1.0
        with pytest.raises(SpeedtestError, match="in time"):
            await speedtest.measure()

    async def test_it_uses_the_proxy_of_the_storage(self):
        network = netproxy.NetworkConfig.from_dict(
            {"proxies": {"discord": {"url": "socks5h://127.0.0.1:1"}}}
        )
        netproxy.install(network)
        try:
            async with speedtest._session() as session:
                assert type(session.connector).__name__ == "ProxyConnector"
            # The proxy is down: the test fails instead of going past it.
            with pytest.raises(SpeedtestError):
                await speedtest.measure()
        finally:
            netproxy.install(netproxy.NetworkConfig())


class TestStart:
    async def test_the_limits_follow_the_measurement(self, line, tmp_path):
        w = worker(tmp_path, upload_limit="50%", download_limit="30 Mbps")
        await w.first_look()
        assert w.result is not None
        assert bandwidth.UPLOAD.mbps == pytest.approx(w.result.upload_mbps / 2)
        assert bandwidth.DOWNLOAD.mbps == 30
        assert json.loads((tmp_path / "speedtest.json").read_text())
        rows = dict(w.rows())
        assert rows["Measured"] == "just now"
        assert rows["Download limit"] == "30.0 Mbps"
        assert "(50% of" in rows["Upload limit"]
        assert rows["Next tests"] == "every 12 hours"

    async def test_a_restart_right_after_a_test_does_not_test_again(
        self, line, tmp_path
    ):
        saved(tmp_path, age=300)
        w = worker(tmp_path, upload_limit="50%")
        await w.first_look()
        assert line.requests == 0
        assert bandwidth.UPLOAD.mbps == 5
        assert dict(w.rows())["Measured"] == "5 min ago"

    async def test_a_failed_test_falls_back_on_the_last_result(self, tmp_path):
        saved(tmp_path, age=5 * 3600)
        w = worker(tmp_path, upload_limit="50%")
        await w.first_look()
        assert bandwidth.UPLOAD.mbps == 5
        measured = dict(w.rows())["Measured"]
        assert measured.startswith("5 hours ago (the new test failed")

    async def test_without_any_result_it_says_so_and_tries_again_soon(
        self, tmp_path, caplog
    ):
        w = worker(
            tmp_path,
            upload_limit="50%",
            download_limit=8,
            speedtest={"interval_hours": 0},
        )
        await w.first_look()
        assert bandwidth.UPLOAD.mbps is None
        assert bandwidth.DOWNLOAD.mbps == 8
        assert "do not work until" in caplog.text
        rows = dict(w.rows())
        assert rows["Speed test"].startswith("failed")
        assert "not in effect" in rows["Upload limit"]
        assert w._delay() == speedtest.RETRY_S

    @pytest.mark.parametrize("text", ["{", "[]", "{}", '{"download_mbps": "x"}'])
    async def test_a_damaged_file_is_ignored(self, tmp_path, text):
        (tmp_path / "speedtest.json").write_text(text)
        w = worker(tmp_path)
        await w.first_look()
        assert w.result is None

    async def test_switched_off_it_contacts_nobody(self, line, tmp_path):
        w = worker(tmp_path, upload_limit=20, speedtest={"enabled": False})
        await w.first_look()
        w.start()
        assert w._task is None and line.requests == 0
        assert bandwidth.UPLOAD.mbps == 20
        assert dict(w.rows()) == {
            "Speed test": "off",
            "Download limit": "none",
            "Upload limit": "20.0 Mbps",
        }

    async def test_a_directory_that_cannot_be_written_does_not_stop_it(
        self, line, tmp_path, caplog
    ):
        w = SpeedtestWorker(BandwidthConfig(), str(tmp_path / "gone" / "x.json"))
        await w.first_look()
        assert w.result is not None
        assert "could not be saved" in caplog.text


class TestRepeating:
    @pytest.fixture
    def results(self, monkeypatch):
        """Every test gives the next of these; an exception is raised."""
        queue: List[Any] = []

        async def measure():
            outcome = queue.pop(0) if queue else Result(1, 1, 1, time.time())
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(speedtest, "measure", measure)
        return queue

    @staticmethod
    async def until(condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(0.005)

    async def test_a_new_test_moves_the_limit(self, results, tmp_path, monkeypatch):
        results += [Result(100, 20, 5, time.time()), Result(50, 10, 5, time.time())]
        w = worker(tmp_path, upload_limit="80%")
        await w.first_look()
        assert bandwidth.UPLOAD.mbps == 16
        monkeypatch.setattr(w, "_delay", lambda: 0.01 if results else 99)
        w.start()
        await self.until(lambda: bandwidth.UPLOAD.mbps == 8)
        await w.stop()

    async def test_a_failure_keeps_the_limit(self, results, tmp_path, monkeypatch):
        results += [Result(100, 20, 5, time.time()), SpeedtestError("no")]
        w = worker(tmp_path, upload_limit="80%")
        await w.first_look()
        monkeypatch.setattr(w, "_delay", lambda: 0.01 if results else 99)
        w.start()
        await self.until(lambda: w.error == "no")
        await w.stop()
        assert bandwidth.UPLOAD.mbps == 16

    async def test_it_waits_for_running_transfers(self, results, tmp_path, monkeypatch):
        results += [Result(100, 20, 5, time.time()), Result(50, 10, 5, time.time())]
        monkeypatch.setattr(speedtest, "BUSY_CHECK_S", 0.01)
        w = worker(tmp_path)
        await w.first_look()
        monkeypatch.setattr(w, "_delay", lambda: 0.01 if results else 99)
        async with activity.track("upload"):
            w.start()
            await asyncio.sleep(0.1)
            assert len(results) == 1
        await self.until(lambda: not results)
        await w.stop()

    async def test_only_at_the_start(self, results, tmp_path):
        w = worker(tmp_path, upload_limit="80%", speedtest={"interval_hours": 0})
        await w.first_look()
        w.start()
        assert w._task is None
        assert dict(w.rows())["Next tests"] == "only at the start"
        await w.stop()

    async def test_the_interval_is_the_one_configured(self, results, tmp_path):
        w = worker(tmp_path, speedtest={"interval_hours": 0.5})
        await w.first_look()
        assert w._delay() == 1800
