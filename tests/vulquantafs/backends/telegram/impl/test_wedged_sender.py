"""A Telegram request that is cancelled or times out must leave a sender
the next call can reconnect.

The RPC-only client disables Telethon's update loop, so nothing pings the
connection. When the network disappears with its packets dropped instead
of refused, the socket stays half-open, ``is_connected()`` keeps returning
True, and every request hangs until the caller's bound cancels it. The
sender then looks dead forever -- after Telegram recovers, no read ever
succeeds again, and with the mirror store down too, downloads have
nowhere left to go. Dropping the sender on a dead request forces the next
call through a fresh ``connect()``.
"""

import asyncio
from unittest.mock import Mock

import pytest

from vulquantafs.backends.telegram import impl
from vulquantafs.backends.telegram.impl.telethon import (
    TelethonAPI,
)
from vulquantafs.errors import RpcTimeoutError


class WedgedClient:
    """A client that claims to be connected while every request hangs."""

    def __init__(self):
        self.connected = True
        self.connect_calls = 0
        self.disconnect_calls = 0

    def is_connected(self) -> bool:
        return self.connected

    async def connect(self) -> None:
        self.connect_calls += 1
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.connected = False


async def _hang() -> None:
    await asyncio.Event().wait()


async def _answer(value: int) -> int:
    return value


class TestWedgedSenderRecovery:
    @pytest.mark.asyncio
    async def test_a_cancelled_request_drops_the_sender_and_the_next_call_reconnects(
        self,
    ):
        client = WedgedClient()
        api = TelethonAPI(client)  # type: ignore[arg-type]

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(api._connected_rpc("the probe", client, _hang), 0.05)  # type: ignore[arg-type]

        await asyncio.sleep(0.1)
        assert client.disconnect_calls == 1
        assert client.is_connected() is False

        assert await api._connected_rpc("the probe", client, lambda: _answer(7)) == 7  # type: ignore[arg-type]
        assert client.connect_calls == 1

    @pytest.mark.asyncio
    async def test_a_timed_out_request_drops_the_sender_too(self, mocker):
        client = WedgedClient()
        api = TelethonAPI(client)  # type: ignore[arg-type]
        cfg = Mock()
        cfg.vulquantafs.transfer.rpc_timeout_s = 0.05
        mocker.patch(
            # The bound lives in ITDLibClient._bounded, on the interface
            # module; patching telethon's own import never reaches it and
            # the test waits out the real (120 s) default instead.
            "vulquantafs.backends.telegram.interface.get_config",
            return_value=cfg,
        )

        with pytest.raises(RpcTimeoutError):
            await api._connected_rpc("the probe", client, _hang)  # type: ignore[arg-type]

        await asyncio.sleep(0.1)
        assert client.disconnect_calls == 1

        assert await api._connected_rpc("the probe", client, lambda: _answer(7)) == 7  # type: ignore[arg-type]
        assert client.connect_calls == 1

    @pytest.mark.asyncio
    async def test_a_connected_sender_is_not_dropped_after_a_successful_call(self):
        client = WedgedClient()
        api = TelethonAPI(client)  # type: ignore[arg-type]

        assert await api._connected_rpc("the probe", client, lambda: _answer(7)) == 7  # type: ignore[arg-type]

        await asyncio.sleep(0.1)
        assert client.disconnect_calls == 0
        assert client.is_connected() is True


class TestInflightRpcCap:
    """Telegram RPCs beyond the global cap wait for a free slot.

    During an outage every caller keeps queueing requests on its sender;
    bounding the number in flight keeps Telethon's queues (and the event
    loop) from drowning a small host. The wait is covered by the caller's
    bound, so a stuck slot surfaces as a timeout and failover proceeds.
    """

    @pytest.mark.asyncio
    async def test_an_rpc_beyond_the_cap_waits_for_a_free_slot(self, mocker):
        client = WedgedClient()
        api = TelethonAPI(client)  # type: ignore[arg-type]
        slot_held = asyncio.Event()
        release_slot = asyncio.Event()

        async def holder() -> None:
            async with impl.telethon._rpc_slots:
                slot_held.set()
                await release_slot.wait()

        mocker.patch.object(impl.telethon, "_rpc_slots", asyncio.Semaphore(1))
        holding = asyncio.create_task(holder())
        await asyncio.wait_for(slot_held.wait(), 5)

        answered = asyncio.create_task(
            api._connected_rpc("the probe", client, lambda: _answer(7))  # type: ignore[arg-type]
        )
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(answered, 0.2)
        answered.cancel()
        await asyncio.gather(answered, return_exceptions=True)

        release_slot.set()
        await holding
        retried = asyncio.create_task(
            api._connected_rpc("the probe", client, lambda: _answer(7))  # type: ignore[arg-type]
        )
        assert await asyncio.wait_for(retried, 5) == 7

    @pytest.mark.asyncio
    async def test_a_finished_rpc_frees_its_slot_for_the_next_one(self, mocker):
        client = WedgedClient()
        api = TelethonAPI(client)  # type: ignore[arg-type]
        mocker.patch.object(impl.telethon, "_rpc_slots", asyncio.Semaphore(1))

        for _ in range(3):
            assert await api._connected_rpc("the probe", client, lambda: _answer(7)) == 7  # type: ignore[arg-type]

    def test_the_default_cap_is_the_module_constant(self):
        # The live semaphore is shared with every other test, so its
        # remaining value says nothing; a fresh interpreter reads the
        # wiring as shipped.
        import subprocess
        import sys

        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "from vulquantafs.backends.telegram.impl import telethon\n"
                "print(telethon._rpc_slots._value, telethon.MAX_INFLIGHT_RPCS)\n",
            ],
            capture_output=True,
            text=True,
            check=True,
        )

        assert probe.stdout.split() == ["128", "128"]
