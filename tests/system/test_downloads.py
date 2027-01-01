"""What a WebDAV client gets back for the ways it can ask for a file."""

import asyncio
import email.utils
import os
import time

import pytest

from tests.system.harness import clients

DATA = os.urandom(1_300_000)


@pytest.mark.parametrize(
    "asked, status, content, described",
    [
        (None, 200, DATA, None),
        ("bytes=0-0", 206, DATA[:1], "bytes 0-0/1300000"),
        (
            "bytes=299990-300010",
            206,
            DATA[299990:300011],
            "bytes 299990-300010/1300000",
        ),
        ("bytes=1048570-", 206, DATA[1048570:], "bytes 1048570-1299999/1300000"),
        ("bytes=1299999-9999999", 206, DATA[-1:], "bytes 1299999-1299999/1300000"),
        # Used to be answered with the first 501 bytes.
        ("bytes=-500", 206, DATA[-500:], "bytes 1299500-1299999/1300000"),
        ("bytes=-9999999", 206, DATA, "bytes 0-1299999/1300000"),
        ("bytes=1300000-", 416, None, "bytes */1300000"),
        ("bytes=-0", 416, None, "bytes */1300000"),
        # Not understood, or more than one range: the whole file.
        ("bytes=5-2", 200, DATA, None),
        ("bytes=0-1,5-6", 200, DATA, None),
        ("bytes=a-b", 200, DATA, None),
        ("lines=1-2", 200, DATA, None),
    ],
    ids=lambda value: "data" if isinstance(value, bytes) else str(value),
)
async def test_ranges(world, server, asked, status, content, described):
    async with clients(server) as c:
        dav = c["webdav"]
        await dav.put("/file", DATA)
        headers = {"Range": asked} if asked else {}
        async with dav.session.get(f"{dav.base}/file", headers=headers) as resp:
            body = await resp.read()
        assert resp.status == status
        if content is not None:
            assert body == content
            assert int(resp.headers["Content-Length"]) == len(content)
        if described is not None:
            assert resp.headers["Content-Range"] == described


async def test_an_empty_file_can_be_downloaded(world, server):
    """The announced length was -1, which broke the connection."""
    async with clients(server) as c:
        for upload in c.values():
            for name, data in (("/new", b""), ("/old", b"x"), ("/old", b"")):
                await upload.put(name, data)
            for name in ("/new", "/old"):
                assert await c["webdav"].get(name) == b""
                assert await c["sftp"].get(name) == b""
            for name in ("/new", "/old"):
                await upload.remove(name)


async def test_dates_are_http_dates(world, server):
    async with clients(server) as c:
        dav = c["webdav"]
        await dav.put("/file", b"x")
        for method in ("GET", "HEAD"):
            async with dav.session.request(method, f"{dav.base}/file") as resp:
                when = email.utils.parsedate_to_datetime(resp.headers["Last-Modified"])
            assert abs(when.timestamp() - time.time()) < 60


async def test_a_folder_is_not_a_download(world, server):
    async with clients(server) as c:
        dav = c["webdav"]
        async with dav.session.get(f"{dav.base}/") as resp:
            assert resp.status == 405


async def test_a_connection_survives_a_pause(world, server):
    """The server hung up after five seconds, at times just when the client
    sent its next request."""
    reader, writer = await asyncio.open_connection("127.0.0.1", server.http)
    request = b"OPTIONS /webdav/ HTTP/1.1\r\nHost: x\r\n\r\n"
    for pause in (6, 0):
        writer.write(request)
        assert (await reader.readline()).startswith(b"HTTP/1.1 ")
        await asyncio.sleep(pause)
        length = 0
        while line := (await reader.readline()).strip().lower():
            if line.startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        await reader.readexactly(length)
    writer.close()
