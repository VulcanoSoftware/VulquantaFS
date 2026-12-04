"""The simulated outages and their injection points."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import aiohttp
import pytest
import requests
from github import Github

from vulquantafs.backends.telegram.interface import ITDLibClient
from vulquantafs.core.repository.impl.metadata.breaker import is_unreachable_error
from vulquantafs.errors import RpcTimeoutError
from vulquantafs.utils import outage
from vulquantafs.utils.outage import (
    SimulatedAiohttpError,
    SimulatedOutageError,
    SimulatedRequestsError,
    gate,
    gate_github,
    gate_sync,
    registry,
)


@pytest.fixture(autouse=True)
def clean_registry(mocker):
    mocker.patch.object(outage, "HOLD_POLL_SECONDS", 0.01)
    registry.stop_all()
    yield
    registry.stop_all()


class TestRegistry:
    @pytest.mark.parametrize(
        "platform, mode, delay",
        [
            ("ftp", "down", 0),
            ("github", "gone", 0),
            ("github", "slow", -1),
            ("github", "slow", float("inf")),
            ("github", "slow", float("nan")),
        ],
    )
    def test_rejects_nonsense(self, platform, mode, delay):
        with pytest.raises(ValueError):
            registry.start(platform, mode, delay)

    def test_status_names_every_platform(self):
        registry.start("discord", "down")
        status = registry.status()
        assert set(status) == {"telegram", "discord", "github", "gitlab"}
        assert status["discord"] and status["discord"]["mode"] == "down"
        assert status["github"] is None


class TestGates:
    async def test_down_refuses_with_the_transports_own_error_type(self):
        registry.start("discord", "down")
        registry.start("gitlab", "down")
        with pytest.raises(aiohttp.ClientError):
            await gate("discord", "x", SimulatedAiohttpError)
        with pytest.raises(requests.exceptions.ConnectionError) as caught:
            await asyncio.to_thread(gate_sync, "gitlab", "x")
        assert is_unreachable_error(caught.value)
        await gate("telegram", "x")  # the others stay healthy

    async def test_silent_holds_until_lifted(self):
        registry.start("telegram", "silent")
        held = asyncio.create_task(gate("telegram", "x"))
        await asyncio.sleep(0.05)
        assert not held.done()
        state = registry.status()["telegram"]
        assert state and state["waiting"] == 1
        registry.stop("telegram")
        await asyncio.wait_for(held, 1)

    async def test_a_replacing_outage_applies_to_held_calls(self):
        registry.start("telegram", "silent")
        held = asyncio.create_task(gate("telegram", "x"))
        await asyncio.sleep(0.05)
        registry.start("telegram", "down")
        with pytest.raises(SimulatedOutageError):
            await asyncio.wait_for(held, 1)

    async def test_slow_delays_and_then_lets_the_call_through(self):
        registry.start("telegram", "slow", 0.1)
        await asyncio.wait_for(gate("telegram", "x"), 1)

    async def test_a_held_thread_gives_up_like_a_client_timeout(self, mocker):
        mocker.patch.object(outage, "SYNC_HOLD_SECONDS", 0.05)
        registry.start("github", "silent")
        with pytest.raises(SimulatedRequestsError, match="not answered"):
            await asyncio.to_thread(gate_sync, "github", "x")

    async def test_the_event_loop_itself_is_never_blocked(self):
        registry.start("github", "silent")
        with pytest.raises(SimulatedRequestsError):
            gate_sync("github", "x")
        registry.start("github", "slow", 30)
        gate_sync("github", "x")


class TestTelegramRpcBound:
    async def test_silence_runs_into_the_rpc_timeout(self, mocker):
        config = Mock()
        config.vulquantafs.transfer.rpc_timeout_s = 0.1
        mocker.patch(
            "vulquantafs.backends.telegram.interface.get_config", return_value=config
        )
        registry.start("telegram", "silent")
        sent = False

        async def rpc():
            nonlocal sent
            sent = True

        with pytest.raises(RpcTimeoutError):
            await asyncio.wait_for(ITDLibClient._bounded(Mock(), "ping", rpc()), 2)
        assert not sent

    async def test_down_refuses_without_sending(self, mocker):
        config = Mock()
        config.vulquantafs.transfer.rpc_timeout_s = 1
        mocker.patch(
            "vulquantafs.backends.telegram.interface.get_config", return_value=config
        )
        registry.start("telegram", "down")
        action = asyncio.get_running_loop().create_future()
        with pytest.raises(ConnectionError):
            await ITDLibClient._bounded(Mock(), "ping", action)
        assert action.cancelled()


class _Repo(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"full_name": "o/r", "name": "r"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestGithubClient:
    async def test_a_real_pygithub_client_is_gated(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Repo)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            client = gate_github(
                Github(base_url=f"http://127.0.0.1:{server.server_port}", retry=None)
            )

            def read() -> str:
                return client.get_repo("o/r").full_name

            assert await asyncio.to_thread(read) == "o/r"
            registry.start("github", "down")
            with pytest.raises(requests.exceptions.ConnectionError):
                await asyncio.to_thread(read)
            registry.stop("github")
            assert await asyncio.to_thread(read) == "o/r"
        finally:
            server.shutdown()
            server.server_close()
