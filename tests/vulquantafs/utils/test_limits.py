"""The fixed caps on SFTP sessions, streaming uploads and Telegram RPCs."""

import asyncio
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest

from vulquantafs.app.sftp import SessionRegistry, handles, start_sftp_server
from vulquantafs.app.sftp.handles import WriteHandle
from vulquantafs.app.sftp.server import MAX_SESSIONS
from vulquantafs.backends.telegram import interface
from vulquantafs.backends.telegram.interface import ITDLibClient, TDLibApi
from vulquantafs.config import SFTPConfig
from vulquantafs.core import Ops
from vulquantafs.errors import RpcSlotTimeoutError, RpcTimeoutError
from vulquantafs.utils import limits
from vulquantafs.utils.limits import LoopLocalSemaphore


def test_the_caps():
    assert MAX_SESSIONS == 32
    assert limits.MAX_CONCURRENT_UPLOADS == 8
    assert limits.MAX_INFLIGHT_RPCS == 128


def test_each_event_loop_gets_its_own_semaphore():
    holder = LoopLocalSemaphore(1)

    async def get():
        semaphore = holder.get()
        assert semaphore is holder.get()
        await semaphore.acquire()
        return semaphore

    assert asyncio.run(get()) is not asyncio.run(get())


@pytest.fixture
def rpc(mocker):
    """A bounded-call helper with one slot and a short rpc timeout."""
    slots = LoopLocalSemaphore(1)
    mocker.patch.object(interface, "rpc_slots", slots)
    config = Mock()
    config.vulquantafs.transfer.rpc_timeout_s = 0.05
    mocker.patch.object(interface, "get_config", return_value=config)
    return slots, config


async def test_a_queued_rpc_is_not_mistaken_for_a_silent_network(rpc):
    slots, _ = rpc
    await slots.get().acquire()
    action = asyncio.get_running_loop().create_future()

    with pytest.raises(RpcSlotTimeoutError):
        await ITDLibClient._bounded(Mock(), "get_messages", action)

    assert action.cancelled()
    assert issubclass(RpcSlotTimeoutError, RpcTimeoutError)


@pytest.mark.parametrize("timeout", [0, 0.05])
async def test_the_rpc_slot_is_given_back(rpc, timeout):
    slots, config = rpc
    config.vulquantafs.transfer.rpc_timeout_s = timeout

    async def ok():
        return 1

    async def boom():
        raise OSError("x")

    assert await ITDLibClient._bounded(Mock(), "a", ok()) == 1
    with pytest.raises(OSError):
        await ITDLibClient._bounded(Mock(), "b", boom())
    assert not slots.get().locked()


async def test_a_cancelled_queued_rpc_closes_its_coroutine(rpc):
    slots, config = rpc
    config.vulquantafs.transfer.rpc_timeout_s = 0
    await slots.get().acquire()

    async def never_run():
        raise AssertionError("must not run")

    action = never_run()
    task = asyncio.create_task(ITDLibClient._bounded(Mock(), "a", action))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert action.cr_frame is None  # closed, so no "never awaited" warning


async def test_closing_the_api_closes_every_session_even_if_one_fails():
    broken, bot, account = Mock(), Mock(), Mock()
    broken.close = AsyncMock(side_effect=OSError("gone"))
    bot.close, account.close = AsyncMock(), AsyncMock()

    with pytest.raises(OSError):
        await TDLibApi(bots=[broken, bot], account=account).close()

    bot.close.assert_awaited_once()
    account.close.assert_awaited_once()


class CountingOps:
    """Counts the uploads that are busy storing a chunk at the same time."""

    def __init__(self):
        self.busy = 0
        self.peak = 0
        self.received: dict = {}

    def as_mock(self):
        ops = Mock(spec=Ops)

        async def upload_from_stream(stream, size, remote):
            data = bytearray()
            async for chunk in stream:
                self.busy += 1
                self.peak = max(self.peak, self.busy)
                await asyncio.sleep(0.005)
                self.busy -= 1
                data += chunk
            self.received[remote] = bytes(data)

        ops.upload_from_stream = upload_from_stream
        return ops


async def test_only_so_many_uploads_store_bytes_at_once(mocker):
    mocker.patch.object(handles, "upload_slots", LoopLocalSemaphore(2))
    ops = CountingOps()
    shared = ops.as_mock()

    async def upload(i):
        handle = WriteHandle(shared, f"/{i}", buffer_max_bytes=1 << 20)
        for n in range(5):
            await handle.write(n * 10, bytes([i]) * 10)
        await handle.close()

    await asyncio.wait_for(asyncio.gather(*(upload(i) for i in range(6))), 10)

    assert ops.peak == 2
    assert ops.received == {f"/{i}": bytes([i]) * 50 for i in range(6)}
    assert not handles.upload_slots.get().locked()


async def test_an_idle_client_does_not_keep_other_uploads_out(mocker):
    mocker.patch.object(handles, "upload_slots", LoopLocalSemaphore(1))
    mocker.patch.object(handles, "UPLOAD_SLOT_WAIT_SECONDS", 60)
    ops = CountingOps()
    shared = ops.as_mock()
    idle = WriteHandle(shared, "/idle", buffer_max_bytes=1 << 20)
    await idle.write(0, b"a")
    await asyncio.sleep(0.05)  # stored; now waiting for the client

    other = WriteHandle(shared, "/other", buffer_max_bytes=1 << 20)
    await other.write(0, b"b")
    await asyncio.wait_for(other.close(), 5)
    await asyncio.wait_for(idle.close(), 5)

    assert ops.received == {"/idle": b"a", "/other": b"b"}


async def test_a_full_house_delays_an_upload_but_never_blocks_it(mocker):
    slots = LoopLocalSemaphore(1)
    mocker.patch.object(handles, "upload_slots", slots)
    mocker.patch.object(handles, "UPLOAD_SLOT_WAIT_SECONDS", 0.05)
    await slots.get().acquire()
    ops = CountingOps()
    handle = WriteHandle(ops.as_mock(), "/f", buffer_max_bytes=1 << 20)

    await handle.write(0, b"data")
    await asyncio.wait_for(handle.close(), 5)

    assert ops.received == {"/f": b"data"}
    assert slots.get().locked()  # it never released a slot it did not hold


async def test_sftp_sessions_beyond_the_cap_are_refused(tmp_path):
    config = Mock()
    config.vulquantafs.users = {}
    config.vulquantafs.sftp = SFTPConfig(
        enabled=True,
        host="127.0.0.1",
        port=0,
        host_key_file=str(tmp_path / "key"),
        authorized_keys_dir=None,
        upload_buffer_size_mb=1,
        upload_buffer_dir=None,
        max_ahead_gap_mb=1024,
    )
    sessions = SessionRegistry(limit=2)
    acceptor = await start_sftp_server({}, config, sessions)
    assert acceptor is not None
    port = acceptor.get_port()

    async def connect():
        return await asyncio.wait_for(
            asyncssh.connect(
                "127.0.0.1",
                port,
                known_hosts=None,
                username="anyone",
                password="x",
                client_keys=None,
                config=None,
            ),
            5,
        )

    try:
        first, second = await connect(), await connect()
        with pytest.raises((asyncssh.Error, OSError)):
            await connect()
        assert len(sessions) == 2

        first.close()
        await first.wait_closed()
        for _ in range(100):
            if len(sessions) < 2:
                break
            await asyncio.sleep(0.01)
        third = await connect()

        sessions.close_all()
        await asyncio.wait_for(second.wait_closed(), 5)
        await asyncio.wait_for(third.wait_closed(), 5)
        assert len(sessions) == 0
    finally:
        acceptor.close()
        await acceptor.wait_closed()


async def test_a_handshake_that_never_gets_to_authentication_frees_its_slot(
    tmp_path, monkeypatch
):
    """A dead handshake must not hold a session slot for ever."""
    from vulquantafs.app import sftp as sftp_package

    monkeypatch.setattr(sftp_package, "LOGIN_TIMEOUT_SECONDS", 1)
    config = Mock()
    config.vulquantafs.users = {}
    config.vulquantafs.sftp = SFTPConfig(
        enabled=True,
        host="127.0.0.1",
        port=0,
        host_key_file=str(tmp_path / "key"),
        authorized_keys_dir=None,
        upload_buffer_size_mb=1,
        upload_buffer_dir=None,
        max_ahead_gap_mb=1024,
    )
    sessions = SessionRegistry(limit=1)
    acceptor = await start_sftp_server({}, config, sessions)
    assert acceptor is not None
    try:
        # A TCP connection that sends nothing at all.
        reader, writer = await asyncio.open_connection("127.0.0.1", acceptor.get_port())
        for _ in range(100):
            if len(sessions) == 1:
                break
            await asyncio.sleep(0.01)
        assert len(sessions) == 1

        # The server hangs up on it once the login time is over.
        await asyncio.wait_for(reader.read(), 5)
        for _ in range(100):
            if len(sessions) == 0:
                break
            await asyncio.sleep(0.01)
        assert len(sessions) == 0
        writer.close()
    finally:
        acceptor.close()
        await acceptor.wait_closed()
