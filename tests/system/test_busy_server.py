"""Many files at once over both protocols while the services misbehave.

What a bulk test with FileZilla does: parallel transfers into new folders,
stores that are slow, drop connections and go away for a while, and a client
that sends a file again when it failed.
"""

import asyncio
import contextlib
import itertools
import random
import time
from collections import Counter
from typing import Dict, List

import pytest

from tests.system.harness import UNKNOWN, Refused, queue_is_empty, sftp, webdav
from tests.system.world import DOWN_REFUSES, DOWN_SILENT

ATTEMPTS = 12
# As FileZilla does it: over SFTP every transfer has a connection of its own.
SESSIONS = 6


def make_files(rng: random.Random, count: int) -> Dict[str, bytes]:
    """Mostly small files, some of several parts, a few empty ones."""
    files = {}
    for i in range(count):
        size = rng.choice([0, 1, 700, 5_000, 20_000, 60_000, 300_000, 300_001])
        if i % 25 == 0:
            size = rng.randrange(1_000_000, 3_500_000)
        folder = f"/map {i % 7}" if i % 3 else f"/map {i % 7}/dieper é"
        files[f"{folder}/bestand-{i:04d} (1).bin"] = rng.randbytes(size)
    return files


@contextlib.asynccontextmanager
async def all_sessions(server):
    """Per protocol the connections its sessions use."""
    async with contextlib.AsyncExitStack() as stack:
        dav = await stack.enter_async_context(webdav(server))
        ssh = [await stack.enter_async_context(sftp(server)) for _ in range(SESSIONS)]
        yield [[dav] * SESSIONS, ssh]


async def ensure_folder(client, path: str) -> None:
    """What clients do: create every level, ignoring that it exists."""
    for end in range(1, len(path)):
        if path[end] == "/":
            try:
                await client.mkdir(path[:end])
            except Refused:
                pass


async def upload_all(connections, files: Dict[str, bytes], failures: Counter) -> None:
    waiting = list(files)

    async def session(client) -> None:
        while waiting:
            path = waiting.pop(0)
            for attempt in range(ATTEMPTS):
                await ensure_folder(client, path)
                try:
                    await client.put(path, files[path])
                    break
                except Refused as ex:
                    failures[str(ex)[-90:]] += 1
                    await complete_or_absent(client, path, len(files[path]))
                    await asyncio.sleep(0.3)
            else:
                pytest.fail(f"{path} failed {ATTEMPTS} times: {failures}")

    async with asyncio.TaskGroup() as group:
        for client in itertools.chain(*connections):
            group.create_task(session(client))


async def complete_or_absent(client, path: str, size: int) -> None:
    """A failed upload may not leave a file for the client to ask about."""
    folder, name = path.rsplit("/", 1)
    try:
        found = await client.list(folder)
    except Refused:
        return
    assert found.get(name, size) in (size, UNKNOWN), f"{path} was left incomplete"


async def check_all(connections, files: Dict[str, bytes], steady: bool = True) -> None:
    """Every folder lists exactly what was sent, and every byte is right.

    While the stores are not ``steady`` a listing may leave a size out, but
    never give a wrong one."""
    expected: Dict[str, Dict[str, int]] = {}
    for path, data in files.items():
        folder, name = path.rsplit("/", 1)
        expected.setdefault(folder, {})[name] = len(data)
    for client, *_ in connections:
        for folder, names in expected.items():
            found = await client.list(folder)
            sizes = {name: size for name, size in found.items() if size is not None}
            for name in list(sizes) if not steady else ():
                if sizes[name] == UNKNOWN:
                    sizes[name] = names.get(name, UNKNOWN)
            assert sizes == names
    wrong: List[str] = []

    async def session(client, waiting: List[str]) -> None:
        while waiting:
            path = waiting.pop()
            for attempt in range(ATTEMPTS):
                try:
                    data = await client.get(path)
                except Refused:
                    if attempt + 1 == ATTEMPTS:
                        raise
                    await asyncio.sleep(0.3)
                else:
                    break
            if data != files[path]:
                wrong.append(f"{path}: {len(data)} of {len(files[path])} bytes")

    async with asyncio.TaskGroup() as group:
        for protocol in connections:
            waiting = list(files)
            for client in protocol:
                group.create_task(session(client, waiting))
    assert not wrong


@pytest.mark.parametrize(
    "server, outage",
    [
        pytest.param(
            {"env": {"VULQUANTAFS_TEST_GITHUB_PAUSE": "1"}, "metadata": metadata},
            outage,
            id=f"{metadata}-{outage}",
        )
        for metadata, outage in (
            ("github", "telegram"),
            ("github", "discord"),
            ("github", "github"),
            ("github", "telegram+discord"),
            ("github, copy on gitlab", "gitlab"),
            ("gitlab", "gitlab"),
        )
    ],
    indirect=["server"],
)
async def test_every_file_arrives_intact(world, server, outage):
    rng = random.Random(7)
    files = make_files(rng, 150)
    world.telegram.delay = world.discord.delay = (0.0, 0.08)
    world.github.delay = world.gitlab.delay = (0.05, 0.3)
    world.telegram.flaky = world.discord.flaky = 0.02
    affected = [getattr(world, name) for name in outage.split("+")]
    failures: Counter = Counter()

    async def trouble() -> None:
        await asyncio.sleep(0.5)
        for service in affected:
            service.down = DOWN_SILENT
        await asyncio.sleep(6)
        for service in affected:
            service.down = None

    async with all_sessions(server) as both:
        started = time.monotonic()
        async with asyncio.TaskGroup() as group:
            group.create_task(trouble())
            group.create_task(upload_all(both, files, failures))
        print(f"uploads took {time.monotonic() - started:.1f} s, failures: {failures}")
        # One service less, and the others dropping connections: the client
        # does not notice. Without either store there is nowhere to go.
        assert not failures or len(affected) > 1
        await check_all(both, files, steady=False)
        await queue_is_empty(server)

        # Each store holds everything by itself now.
        world.telegram.flaky = world.discord.flaky = 0
        for service in (world.telegram, world.discord):
            service.down = DOWN_REFUSES
            await check_all(both, files)
            service.down = None
            await asyncio.sleep(2.5)

    # And so does the metadata, also for a server that starts afresh.
    assert await server.stop() == 0
    await server.start()
    async with all_sessions(server) as both:
        await check_all(both, files)
