"""The server is killed in the middle of its work and started again.

SIGKILL, so nothing gets to clean up or flush. What a client was told is
done must still be there; what it was not told may be missing, but never
half there.
"""

import asyncio
import os
import random
from typing import Dict, Optional, Set

import pytest

from tests.system.harness import UNKNOWN, Refused, clients, queue_is_empty

# The nightly run brings its own.
SEEDS = os.environ.get("VULQUANTAFS_TEST_SEEDS", "").split()

FOLDERS = ("/een", "/twee/diep")


class Client:
    """Works in files of its own and keeps the books on what was confirmed."""

    def __init__(self, name: str, connection, rng: random.Random) -> None:
        self.name, self.connection, self.rng = name, connection, rng
        self.confirmed: Dict[str, bytes] = {}
        # What was asked last without an answer: path -> possible contents,
        # ``None`` for "not there".
        self.unsure: Dict[str, Set[Optional[bytes]]] = {}
        self.number = 0

    async def run(self) -> None:
        while True:
            try:
                await self.step()
            except Refused:
                await asyncio.sleep(0.05)

    async def step(self) -> None:
        free = [p for p in self.confirmed if p not in self.unsure]
        action = self.rng.choices(
            ["new", "again", "remove", "rename"], [6, 1, 1, 1] if free else [1, 0, 0, 0]
        )[0]
        size = self.rng.choice([0, 1, 5_000, 80_000, 700_000, 1_300_000])
        if action == "new":
            self.number += 1
            path = f"{self.rng.choice(FOLDERS)}/{self.name}-{self.number}"
            await self.change({path: self.rng.randbytes(size)}, "put", path)
            return
        path = self.rng.choice(free)
        if action == "again":
            await self.change({path: self.rng.randbytes(size)}, "put", path)
        elif action == "remove":
            await self.change({path: None}, "remove", path)
        else:
            new = f"{path}-r"
            if new not in self.confirmed and new not in self.unsure:
                await self.change(
                    {path: None, new: self.confirmed[path]}, "rename", path, new
                )

    async def change(
        self, after: Dict[str, Optional[bytes]], verb: str, *paths
    ) -> None:
        for path, data in after.items():
            self.unsure[path] = {self.confirmed.get(path), data}
        body = (after[paths[0]],) if verb == "put" else ()
        await getattr(self.connection, verb)(*paths, *body)
        for path, content in after.items():
            del self.unsure[path]
            if content is None:
                self.confirmed.pop(path, None)
            else:
                self.confirmed[path] = content


async def check(connection, workers) -> int:
    """Compare the server with every client's books; returns the file count."""
    listed: Dict[str, int] = {}
    for folder in FOLDERS:
        for name, size in (await connection.list(folder)).items():
            if size is not None:
                listed[f"{folder}/{name}"] = size
    known: Set[str] = set()
    slots = asyncio.Semaphore(8)

    async def read(path: str) -> Optional[bytes]:
        async with slots:
            return await connection.get(path) if path in listed else None

    for worker in workers:
        paths = sorted(worker.confirmed.keys() | worker.unsure.keys())
        for path, data in zip(paths, await asyncio.gather(*map(read, paths))):
            known.add(path)
            allowed = worker.unsure.get(path, {worker.confirmed.get(path)})
            assert data in allowed, (
                f"{path}: {'missing' if data is None else len(data)}, expected one of "
                f"{[None if a is None else len(a) for a in allowed]}"
            )
            if data is not None:
                assert listed[path] in (len(data), UNKNOWN)
            # Settled now: from here on it may not change any more.
            worker.unsure.pop(path, None)
            if data is None:
                worker.confirmed.pop(path, None)
            else:
                worker.confirmed[path] = data
    assert listed.keys() <= known, f"unexpected files: {listed.keys() - known}"
    return len(listed)


@pytest.mark.parametrize("seed", SEEDS or ["1", "2"])
async def test_what_was_confirmed_survives(world, server, seed):
    rng = random.Random(seed)
    world.telegram.delay = world.discord.delay = (0.0, 0.05)
    # Slow enough for the server to have confirmed more than it committed.
    world.github.delay = (0.1, 0.6)
    async with clients(server) as connections:
        await connections["sftp"].mkdir("/een")
        await connections["webdav"].mkdir("/twee")
        await connections["webdav"].mkdir("/twee/diep")
    workers = [
        Client(f"{kind}{i}", None, random.Random(f"{seed}{kind}{i}"))
        for kind in ("webdav", "sftp")
        for i in range(3)
    ]
    files = 0
    for _ in range(4):
        async with clients(server) as connections:
            for worker in workers:
                worker.connection = connections[worker.name[:-1]]
            running = [asyncio.create_task(worker.run()) for worker in workers]
            await asyncio.sleep(rng.uniform(0.5, 4))
            await server.kill()
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
        await server.start()
        async with clients(server) as connections:
            files = await check(connections["webdav"], workers)
            assert await check(connections["sftp"], workers) == files
    assert files > 20
    async with clients(server) as connections:
        await queue_is_empty(server)
        assert await check(connections["webdav"], workers) == files

    # The data directory is lost as well: the stores alone are enough.
    assert await server.stop() == 0
    for leftover in (server.folder / "data").iterdir():
        if leftover.is_file():
            leftover.unlink()
    await server.start()
    async with clients(server) as connections:
        assert await check(connections["webdav"], workers) == files
