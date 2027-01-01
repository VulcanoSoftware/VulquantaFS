"""FileZilla against stores that are slow or away: it leaves after 20 seconds
without a byte, and at the tenth interim response."""

import asyncio
import base64
import time

import pytest

from tests.fakes import impatient
from tests.system.harness import FILESYSTEM, PASSWORD, USER, clients, end
from tests.system.world import DOWN_REFUSES, DOWN_SILENT

# A store of the test world gives up after four seconds by itself; the real
# ones take longer.
PATIENT = {"env": {"VULQUANTAFS_TEST_PATIENCE": "60"}}
PERSON = base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()


async def filezilla(server, method: str, path: str, body: bytes = b""):
    status, data, interim = await impatient.ask(
        server.http,
        method,
        f"/webdav/{FILESYSTEM}{path}",
        body=body,
        headers={"Authorization": f"Basic {PERSON}"},
    )
    assert interim <= 9
    return status, data


@pytest.mark.parametrize("server", [PATIENT], indirect=True)
async def test_the_end_of_an_upload_over_a_slow_line(world, server):
    """Every store takes 25 seconds to confirm what it received."""
    world.telegram.delay = world.discord.delay = (25, 25)
    status, _ = await filezilla(server, "PUT", "/large", b"large" * 500_000)
    assert status in (200, 201, 204)
    world.telegram.delay = world.discord.delay = (0, 0)
    assert await filezilla(server, "GET", "/large") == (200, b"large" * 500_000)


@pytest.mark.parametrize("kind", [DOWN_REFUSES, DOWN_SILENT])
async def test_a_download_while_the_line_is_down(world, server, kind):
    """As on 29 December: nothing outside could be reached for minutes."""
    async with clients(server) as c:
        await c["webdav"].put("/file", b"text" * 100_000)
    await server.stop()
    # Nothing in memory, and no copy on this machine.
    await server.start()
    services = (world.telegram, world.discord, world.github, world.gitlab)
    for service in services:
        service.down = kind
    download = asyncio.create_task(filezilla(server, "GET", "/file"))
    try:
        await asyncio.sleep(50)
        assert not download.done()
        for service in services:
            service.down = None
        assert await download == (200, b"text" * 100_000)
    finally:
        await end([download])


@pytest.mark.parametrize("server", [PATIENT, {}], ids=["waits", "fails"], indirect=True)
async def test_many_small_files_while_a_store_is_away(world, server):
    """Each of them waited ten seconds for Discord."""
    world.discord.down = DOWN_SILENT
    began = time.monotonic()
    for i in range(20):
        status, _ = await filezilla(server, "PUT", f"/{i}", b"%d" % i * 1000)
        assert status in (200, 201, 204)
    assert time.monotonic() - began < 60
    world.discord.down = None
    async with clients(server) as c:
        for i in range(20):
            assert await c["sftp"].get(f"/{i}") == b"%d" % i * 1000
