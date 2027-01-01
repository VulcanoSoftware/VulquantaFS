"""A client that gives up after a silence, against the real HTTP server."""

import asyncio
import functools
import time
from typing import Any, AsyncIterator, List
from unittest.mock import AsyncMock, Mock

import pytest
from uvicorn.config import Config
from uvicorn.server import Server

from asgidav import patience
from asgidav.app import create_app
from asgidav.folder import Folder
from asgidav.resource import Resource
from tests.fakes import impatient
from tests.fakes.impatient import FILEZILLA
from vulquantafs.app.http_protocol import InterimProtocol


class Passing(Exception):
    pass


class Slow:
    """What the only file, ``/f``, does."""

    def __init__(self) -> None:
        self.fails: List[Exception] = []
        self.pause = 0.0
        self.break_off = False
        self.stored = b""
        self.member: Any = AsyncMock(spec=Resource)
        self.member.content_length.return_value = 6
        self.member.content_type.return_value = "text/plain"
        self.member.last_modified.return_value = 0
        self.member.get_content.side_effect = self.get_content
        self.member.overwrite.side_effect = self.overwrite

    async def get_content(self, begin=0, end=-1) -> AsyncIterator[bytes]:
        async def chunks():
            await asyncio.sleep(self.pause)
            if self.fails:
                raise self.fails.pop(0)
            yield b"abc"
            if self.break_off:
                raise Passing("half way")
            yield b"def"

        return chunks()

    async def overwrite(self, content, size) -> None:
        self.stored = b"".join([c async for c in content])
        await asyncio.sleep(self.pause)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(patience, "FIRST_AFTER_S", 0.2)
    monkeypatch.setattr(patience, "NEXT_AFTER_S", 0.3)
    monkeypatch.setattr(patience, "CHECK_S", 0.02)
    monkeypatch.setattr(patience, "RETRY_EVERY_S", 0.1)
    monkeypatch.setattr(
        patience, "RETRY_FOR_S", {patience.FEW: 0.8, patience.MANY: 1.5}
    )


@pytest.fixture
async def server():
    file = Slow()

    async def member(path: str):
        return file.member if path.strip("/") == "f" else AsyncMock(spec=Folder)

    app = create_app(member, passing=lambda ex: isinstance(ex, Passing))
    running = Server(Config(app, port=0, http=InterimProtocol, log_level="critical"))
    task = asyncio.create_task(running.serve())
    while not running.started:
        await asyncio.sleep(0.01)
    port = running.servers[0].sockets[0].getsockname()[1]
    yield file, port
    running.should_exit = True
    await task


ask = functools.partial(impatient.ask, silence=0.6)


async def test_a_long_upload_is_not_a_silence(server):
    file, port = server
    file.pause = 2.0
    status, _, interim = await ask(port, "PUT", body=b"x" * 9)
    assert status < 300 and 5 <= interim <= patience.MANY
    assert file.stored == b"x" * 9


async def test_a_long_wait_for_a_download_is_not_a_silence(server):
    file, port = server
    file.pause = 2.0
    status, body, interim = await ask(port)
    assert (status, body) == (200, b"abcdef") and 5 <= interim <= patience.MANY


async def test_never_more_than_a_client_takes(server):
    file, port = server
    file.pause = 4.0
    for agent, most in ((FILEZILLA, patience.MANY), ("rclone/v1.60", patience.FEW)):
        assert (await ask(port, agent=agent, silence=9))[2] == most


async def test_a_request_without_a_body_can_use_them_all(server):
    """Nothing reads the body of a download, so its end was never seen."""
    file, port = server

    async def get_content(begin=0, end=-1):
        await asyncio.sleep(3.0)
        return await file.get_content()

    file.member.get_content.side_effect = get_content
    status, body, interim = await ask(port)
    assert (status, body) == (200, b"abcdef") and interim > patience.MANY // 3


async def test_an_older_filezilla_gets_none(server):
    file, port = server
    file.pause = 0.7
    assert await ask(port, agent="FileZilla/3.68.1", silence=9) == (200, b"abcdef", 0)


async def test_a_quick_answer_comes_alone(server):
    _, port = server
    assert await ask(port) == (200, b"abcdef", 0)
    assert (await ask(port, "PUT", body=b"new"))[2] == 0


async def test_a_download_waits_for_a_store(server):
    file, port = server
    file.fails = [Passing("away") for _ in range(6)]
    status, body, interim = await ask(port)
    assert (status, body) == (200, b"abcdef") and interim


async def test_a_store_that_stays_away_is_an_answer(server):
    file, port = server
    file.fails = [Passing("away") for _ in range(99)]
    began = time.monotonic()
    status, body, _ = await ask(port)
    assert status == 503 and b"right now" in body
    assert time.monotonic() - began >= 1.0


async def test_another_error_is_not_repeated(server):
    file, port = server
    file.fails = [ValueError("a mistake")]
    assert (await ask(port))[0] == 500
    assert not file.fails


async def test_a_download_that_broke_off_does_not_start_over(server):
    file, port = server
    file.break_off = True
    with pytest.raises(asyncio.IncompleteReadError) as broken:
        await ask(port)
    assert broken.value.partial == b"abc"


async def test_a_client_that_leaves_ends_the_waiting(server):
    file, port = server
    file.fails = [Passing("away") for _ in range(99)]
    with pytest.raises(TimeoutError):
        await ask(port, silence=0.1)
    await asyncio.sleep(0.3)
    left = len(file.fails)
    await asyncio.sleep(0.3)
    assert len(file.fails) == left


async def test_a_slow_upload_leaves_most_for_the_end(server):
    """The store takes nothing for a while in the middle of the upload."""
    file, port = server

    async def overwrite(content, size) -> None:
        async for _ in content:
            await asyncio.sleep(2.0)
            break
        async for _ in content:
            pass
        await asyncio.sleep(1.5)

    file.member.overwrite.side_effect = overwrite
    status, _, interim = await ask(port, "PUT", body=b"x" * 3_000_000, silence=9)
    assert status < 300 and 3 + 4 <= interim <= patience.MANY


async def test_bytes_from_a_buffer_are_no_sign_of_life(server):
    """The client sent the last byte long ago; the store takes them slowly."""
    file, port = server

    async def overwrite(content, size) -> None:
        async for _ in content:
            await asyncio.sleep(0.1)

    file.member.overwrite.side_effect = overwrite
    status, _, interim = await ask(port, "PUT", body=b"x" * 4_000_000, silence=9)
    assert status < 300 and interim >= 3


@pytest.mark.parametrize(
    "agent, allowance",
    [
        ("FileZilla/3.71.0", patience.MANY),
        ("FileZilla/3.70.6", patience.MANY),
        ("FileZilla/3.70.5", 0),
        ("FileZilla Pro", 0),
        ("Microsoft-WebDAV-MiniRedir/10.0", patience.FEW),
        ("", patience.FEW),
    ],
)
def test_what_each_client_takes(agent, allowance):
    headers = [(b"user-agent", agent.encode())]
    scope = {"http_version": "1.1", "headers": headers}
    assert patience.interim_allowance(scope) == allowance
    assert patience.interim_allowance({**scope, "http_version": "1.0"}) == 0
    headers.append((b"x-forwarded-for", b"10.0.0.1"))
    assert patience.interim_allowance(scope) == 0


async def test_no_interim_response_on_a_closing_connection():
    protocol = InterimProtocol.__new__(InterimProtocol)
    protocol.transport = Mock(is_closing=Mock(return_value=True))
    assert protocol.interim() is False
    protocol.transport.write.assert_not_called()
