"""WebDAV transfers over a real connection, the way FileZilla does them.

A run of 20,000 files stopped after five minutes on "Target file already
exists": the empty file a PUT started with was still there when the client,
tired of waiting for the answer, tried again. Before that, parallel
transfers into a new folder failed because both of them created it.
"""

import asyncio
import contextlib
import socket
from typing import Any, Dict, cast

import pytest
import uvicorn

from tests.vulquantafs.core.test_copy_and_move import FakeClient
from vulquantafs.app import webdav as webdav_package
from vulquantafs.core.client import Client
from vulquantafs.core.ops import Ops
from vulquantafs.errors import FileOrDirectoryAlreadyExists, TechnicalError
from vulquantafs.utils import trickle


class Stores:
    """The content store of the fake client, with a hold on its answer."""

    def __init__(self, client: FakeClient) -> None:
        self.answer = asyncio.Event()
        self.answer.set()
        self.received: Dict[str, int] = {}
        self.cancelled = 0
        self.sizes: list = []
        real = client.fc_repo.save

        async def save(file_msg):
            self.sizes.append(file_msg.get_size())
            try:
                sent = await real(file_msg)
                self.received[file_msg.name] = sent[0].size
                await self.answer.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
            return sent

        client.fc_repo.save = save  # type: ignore[method-assign]


@contextlib.asynccontextmanager
async def _serving(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, lifespan="off"))
    task = asyncio.create_task(server.serve([sock]))
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield sock.getsockname()[1]
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)


async def _send(port, method, path, body=b"", headers=None):
    """Send a request without reading the answer."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    fields: Dict[str, Any] = {"Host": "x", "Content-Length": len(body)}
    fields.update(headers or {})
    head = "".join(f"{k}: {v}\r\n" for k, v in fields.items() if v is not None)
    writer.write(f"{method} {path} HTTP/1.1\r\n{head}\r\n".encode() + body)
    await writer.drain()
    return reader, writer


async def _request(port, method, path, body=b"", headers=None):
    reader, writer = await _send(port, method, path, body, headers)
    status = int((await asyncio.wait_for(reader.readline(), 5)).split()[1])
    writer.close()
    return status


async def _until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture
def client() -> FakeClient:
    fake = FakeClient()
    fake.dir_api.root.create_dir("dir")
    return fake


@pytest.fixture
def names(client):
    return lambda: [f.name for f in client.dir_api.root.find_dir("dir").find_files()]


@pytest.fixture
def app(client):
    # Behind a middleware, as in the server: that is what a disconnect has
    # to get through.
    from fastapi import FastAPI

    outer = FastAPI()

    @outer.middleware("http")
    async def passes(request, call_next):
        return await call_next(request)

    outer.mount(
        "/webdav",
        webdav_package.create_webdav_app(
            cast(Dict[str, Client], {"test": client}), "/webdav"
        ),
    )
    return outer


class TestPut:
    async def test_the_file_appears_when_it_is_complete(self, app, client, names):
        stores = Stores(client)
        stores.answer.clear()
        async with _serving(app) as port:
            put = asyncio.create_task(
                _request(port, "PUT", "/webdav/test/dir/a", b"x" * 5000)
            )
            await _until(lambda: stores.received)
            assert names() == []
            stores.answer.set()
            assert await put == 201
        assert names() == ["a"]
        assert stores.sizes == [-1]

    async def test_a_client_that_gave_up_finds_nothing_in_its_way(
        self, app, client, names
    ):
        stores = Stores(client)
        stores.answer.clear()
        async with _serving(app) as port:
            _, writer = await _send(port, "PUT", "/webdav/test/dir/a", b"x" * 5000)
            await _until(lambda: stores.received)
            writer.close()
            await _until(lambda: stores.cancelled)
            assert names() == []
            stores.answer.set()
            again = await _request(port, "PUT", "/webdav/test/dir/a", b"y" * 6000)
            assert again == 201
        assert names() == ["a"]
        fd = await Ops(cast(Client, client)).desc("/dir/a")
        assert [v.size for v in fd.get_versions()] == [6000]

    async def test_a_body_that_breaks_off_leaves_nothing(self, app, client, names):
        stores = Stores(client)
        async with _serving(app) as port:
            _, writer = await _send(
                port,
                "PUT",
                "/webdav/test/dir/a",
                b"x" * 5000,
                {"Content-Length": 9000},
            )
            await _until(lambda: stores.sizes)
            writer.close()
            await _until(lambda: stores.cancelled)
        assert names() == [] and not stores.received

    async def test_a_client_can_leave_while_its_upload_waits_for_memory(
        self, app, client, names, monkeypatch
    ):
        from vulquantafs.core import ops as ops_module

        monkeypatch.setattr(trickle, "TRICKLE_INTERVAL_S", 0.02)
        admitted, waiting = asyncio.Event(), 0

        async def admit(what):
            nonlocal waiting
            waiting += 1
            try:
                await admitted.wait()
            finally:
                waiting -= 1

        monkeypatch.setattr(ops_module.memlimit, "admit", admit)
        async with _serving(app) as port:
            size = {"Content-Length": 9_000_000}
            path = "/webdav/test/dir/a"
            _, writer = await _send(port, "PUT", path, b"x" * 5000, size)
            await _until(lambda: waiting == 1)
            writer.close()
            await _until(lambda: waiting == 0)
            admitted.set()
            assert await _request(port, "PUT", path, b"y") == 201
        assert names() == ["a"]

    async def test_a_chunked_body_is_stored(self, app, client, names):
        """Without a Content-Length it was stored as an empty file, and the
        client was told that everything went well."""
        stores = Stores(client)
        chunked = {"Content-Length": None, "Transfer-Encoding": "chunked"}
        async with _serving(app) as port:
            body = b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
            path = "/webdav/test/dir/"
            assert await _request(port, "PUT", path + "a", body, chunked) == 201
            assert await _request(port, "PUT", path + "b", b"0\r\n\r\n", chunked) == 201
        assert stores.received == {"a": 11}
        assert names() == ["a", "b"]

    async def test_an_empty_body_empties_an_existing_file(self, app, client):
        """The client was told 201 while the old content stayed."""
        ops = Ops(cast(Client, client))
        path = "/webdav/test/dir/a"
        async with _serving(app) as port:
            assert await _request(port, "PUT", path, b"x" * 50) == 201
            assert await _request(port, "PUT", path, b"") == 201
            emptied = await ops.desc("/dir/a")
            assert emptied.get_latest_version().size == 0
            client.file_api.ensure_readable(ops.stat_file("/dir/a"), emptied)
            await ops.cp_file("/dir/a", "/dir/b")
            assert (await ops.desc("/dir/b")).get_latest_version().size == 0
            assert await _request(port, "PUT", path, b"y" * 70) == 201
        fd = await client.file_api.desc(ops.stat_file("/dir/a"), True)
        assert sorted(v.size for v in fd.get_versions()) == [0, 50, 70]
        assert fd.get_latest_version().size == 70

    async def test_two_uploads_of_one_new_file_become_one_file(
        self, app, client, names
    ):
        stores = Stores(client)
        stores.answer.clear()
        async with _serving(app) as port:
            puts = [
                asyncio.create_task(
                    _request(port, "PUT", "/webdav/test/dir/a", b"x" * size)
                )
                for size in (100, 200)
            ]
            await _until(lambda: stores.received)
            await asyncio.sleep(0.05)
            assert len(stores.sizes) == 1
            stores.answer.set()
            assert await asyncio.gather(*puts) == [201, 201]
        assert names() == ["a"]

    async def test_a_failed_upload_leaves_nothing(self, app, client, names):
        async def save(file_msg):
            raise TechnicalError("store down")

        client.fc_repo.save = save  # type: ignore[method-assign]
        async with _serving(app) as port:
            assert await _request(port, "PUT", "/webdav/test/dir/a", b"x") == 500
        assert names() == []

    async def test_reading_the_body_has_stopped_when_a_store_fails(self):
        from vulquantafs.app.webdav.resource import store_upload

        stopped = False

        async def body():
            nonlocal stopped
            try:
                while True:
                    yield b"x" * 1000
                    await asyncio.sleep(0)
            finally:
                stopped = True

        class FailingOps:
            async def upload_from_stream(self, stream, size, path, **kwargs):
                await anext(stream)
                raise TechnicalError("store down")

        with pytest.raises(TechnicalError):
            await store_upload(cast(Ops, FailingOps()), "/a", body(), None)
        assert stopped


class TestMkcol:
    async def test_parallel_transfers_may_both_create_the_folder(self, app, client):
        """The second one got a server error for a folder that was on its way."""
        root = client.dir_api.root
        committed = asyncio.Event()
        pending: Dict[str, asyncio.Future] = {}
        attempts = []

        async def acreate_dir(name):
            attempts.append(name)
            if name in pending or root.find_dirs([name]):
                raise FileOrDirectoryAlreadyExists(name)
            pending[name] = asyncio.get_running_loop().create_future()
            await committed.wait()
            pending.pop(name).set_result(None)
            return type(root).create_dir(root, name)

        async def pending_dir_settled(name):
            if name not in pending:
                return False
            await pending[name]
            return True

        root.acreate_dir = acreate_dir
        root.pending_dir_settled = pending_dir_settled
        async with _serving(app) as port:
            both = [
                asyncio.create_task(_request(port, "MKCOL", "/webdav/test/new/"))
                for _ in range(2)
            ]
            await _until(lambda: len(attempts) == 2)
            committed.set()
            assert await asyncio.gather(*both) == [201, 201]
        assert len(root.find_dirs(["new"])) == 1


class TestTrickle:
    @pytest.fixture(autouse=True)
    def quick(self, monkeypatch):
        monkeypatch.setattr(trickle, "TRICKLE_INTERVAL_S", 0.03)
        monkeypatch.setattr(trickle, "TRICKLE_BUFFER_BYTES", 100)

    async def test_a_busy_store_does_not_stop_the_client(self, monkeypatch):
        monkeypatch.setattr(trickle, "TRICKLE_BACKLOG_BYTES", 200)
        taken = 0

        async def source():
            nonlocal taken
            for _ in range(100):
                taken += 1
                yield b"x" * 10

        async with trickle.trickled(source()) as stream:
            await asyncio.sleep(0.02)
            at_once = taken
            assert at_once  # reading does not wait for the store to begin
            await asyncio.sleep(0.1)
            assert at_once < taken  # still moving, though nothing was read
            await asyncio.sleep(1)
            assert taken <= 23  # but not without a limit
            assert len([chunk async for chunk in stream]) == 100

    async def test_an_error_of_the_source_comes_after_its_bytes(self):
        async def source():
            yield b"a"
            raise ConnectionError("gone")

        got = []
        with pytest.raises(ConnectionError):
            async with trickle.trickled(source()) as stream:
                async for chunk in stream:
                    got.append(chunk)
        assert got == [b"a"]
