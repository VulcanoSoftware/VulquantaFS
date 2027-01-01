"""Random operations in random order, compared with a plain dictionary.

Finds the combinations nobody thinks of: a file removed right after it was
overwritten, a name used again, a folder moved with a fresh upload in it.
Several clients work at once, each in a folder of its own, over whichever
protocol comes up. A failure prints the seed and the operations before it.
"""

import asyncio
import random
from typing import Dict, List, Optional

import pytest

from tests.system.harness import ENCRYPTION, clients, end, layouts, queue_is_empty
from tests.system.world import DOWN_REFUSES

NAMES = ("a", "b", "c d", "é%20", "x.1.2", ".verborgen", "日本", "#?&+")
SIZES = (0, 0, 1, 3_000, 299_999, 300_000, 1_048_577)


class Tree:
    """What one client did, and what its folder should therefore hold."""

    def __init__(self, home: str, seed: str) -> None:
        self.home = home
        self.rng = random.Random(seed)
        # Path to content; ``None`` for a folder.
        self.entries: Dict[str, Optional[bytes]] = {home: None}
        self.done: List[str] = []

    def files(self) -> List[str]:
        return [p for p, content in self.entries.items() if content is not None]

    def folders(self) -> List[str]:
        return [p for p, content in self.entries.items() if content is None]

    def below(self, folder: str) -> List[str]:
        return [p for p in self.entries if p.startswith(f"{folder}/")]

    def free_name(self) -> Optional[str]:
        path = f"{self.rng.choice(self.folders())}/{self.rng.choice(NAMES)}"
        return None if path in self.entries or path.count("/") > 5 else path

    def drop(self, path: str) -> None:
        for gone in (path, *self.below(path)):
            del self.entries[gone]

    def carry(self, old: str, new: str) -> None:
        moved = {new + p[len(old) :]: self.entries[p] for p in (old, *self.below(old))}
        self.drop(old)
        self.entries.update(moved)

    async def step(self, connections) -> None:
        protocol = self.rng.choice(sorted(connections))
        client = connections[protocol]
        action = self.rng.choices(
            [
                "put",
                "over",
                "mkdir",
                "rename",
                "move",
                "copy",
                "remove",
                "rmdir",
                "get",
            ],
            [6, 3, 2, 3, 2, 2, 3, 1, 2],
        )[0]
        files = self.files()
        folders = [f for f in self.folders() if f != self.home]
        new = self.free_name()
        note = f"{protocol} {action}"
        if action == "put" and new:
            data = self.rng.randbytes(self.rng.choice(SIZES))
            self.done.append(f"{note} {new} {len(data)}")
            await client.put(new, data)
            self.entries[new] = data
        elif action == "over" and files:
            path, data = self.rng.choice(files), self.rng.randbytes(
                self.rng.choice(SIZES)
            )
            self.done.append(f"{note} {path} {len(data)}")
            await client.put(path, data)
            self.entries[path] = data
        elif action == "mkdir" and new:
            self.done.append(f"{note} {new}")
            await client.mkdir(new)
            self.entries[new] = None
        elif action == "rename" and files and new:
            path = self.rng.choice(files)
            self.done.append(f"{note} {path} {new}")
            await client.rename(path, new)
            self.carry(path, new)
        elif action == "move" and folders and new:
            path = self.rng.choice(folders)
            if not f"{new}/".startswith(f"{path}/"):
                self.done.append(f"{note} {path} {new}")
                await client.rename(path, new)
                self.carry(path, new)
        elif action == "copy" and files and new:
            path = self.rng.choice(files)
            self.done.append(f"{note} {path} {new}")
            await connections["webdav"].copy(path, new)
            self.entries[new] = self.entries[path]
        elif action == "remove" and files:
            path = self.rng.choice(files)
            self.done.append(f"{note} {path}")
            await client.remove(path)
            self.drop(path)
        elif action == "rmdir" and folders:
            path = self.rng.choice(folders)
            self.done.append(f"{note} {path}")
            if protocol == "sftp" and self.below(path):
                # SFTP removes only what is empty.
                client = connections["webdav"]
            await client.rmdir(path)
            self.drop(path)
        elif action == "get" and files:
            path = self.rng.choice(files)
            self.done.append(f"{note} {path}")
            assert await client.get(path) == self.entries[path], path

    async def check(self, connections) -> None:
        for client in connections.values():
            for folder in self.folders():
                expected = {
                    p.rsplit("/", 1)[1]: None if content is None else len(content)
                    for p, content in self.entries.items()
                    if p != self.home and p.rsplit("/", 1)[0] == folder
                }
                assert await client.list(folder) == expected, folder
            for path in self.files():
                assert await client.get(path) == self.entries[path], path


@layouts(["1", "2", "3"], fewer=["1"])
async def test_the_server_agrees_with_a_dictionary(world, server, seed):
    await compare(world, server, seed)


@layouts(["4"], fewer=["4"])
async def test_encryption_is_turned_on_along_the_way(world, server, seed, request):
    """What is there keeps its plain names, next to encrypted ones."""
    settings = request.node.callspec.params["server"]
    encrypted = {**settings, "vulquantafs": {"encryption": ENCRYPTION}}
    await compare(world, server, seed, then=encrypted)


@layouts(["5"], fewer=["5"])
async def test_the_metadata_stores_come_and_go(world, server, seed):
    """Every operation succeeds all the same, and outlives the server."""
    await compare(world, server, seed, unsteady=True)


async def compare(
    world, server, seed: str, then: Optional[dict] = None, unsteady: bool = False
) -> None:
    world.telegram.delay = world.discord.delay = (0.0, 0.01)
    world.github.delay = world.gitlab.delay = (0.0, 0.05)
    trees = [Tree(f"/thuis{i}", f"{seed}-{i}") for i in range(4)]

    async def everyone(work) -> None:
        for tree, result in zip(
            trees,
            await asyncio.gather(
                *(work(tree) for tree in trees), return_exceptions=True
            ),
        ):
            if isinstance(result, BaseException):
                print("\n".join(tree.done[-60:]))
                raise result

    async def come_and_go() -> None:
        rng = random.Random(f"{seed}-stores")
        while True:
            await asyncio.sleep(rng.uniform(0.2, 1.5))
            for service in (world.github, world.gitlab):
                service.down = rng.choice([None, DOWN_REFUSES])

    async with clients(server) as connections:
        await everyone(lambda tree: connections["webdav"].mkdir(tree.home))
    for ending in (server.kill, server.stop, server.kill):
        async with clients(server) as connections:

            async def work(tree: Tree) -> None:
                for _ in range(35):
                    await tree.step(connections)
                await tree.check(connections)

            changing = asyncio.create_task(come_and_go()) if unsteady else None
            await everyone(work)
            if changing is not None:
                await end([changing])
        await ending()
        world.github.down = world.gitlab.down = None
        if then is not None:
            server.configure(**then)
        await server.start()
        async with clients(server) as connections:
            await everyone(lambda tree: tree.check(connections))
    async with clients(server) as connections:
        await queue_is_empty(server)
        world.telegram.down = "refuses"
        await everyone(lambda tree: tree.check(connections))


@layouts(["1"], fewer=["1"])
async def test_what_was_removed_does_not_move_along(world, server, seed):
    """Removals reach the metadata store later than the folder's new name."""
    for turn in range(3):
        async with clients(server) as connections:
            dav = connections["webdav"]
            await dav.mkdir(f"/{turn}")
            await dav.mkdir(f"/{turn}/leeg")
            for name in ("a", "b", "leeg/c"):
                await dav.put(f"/{turn}/{name}", b"data")
            await asyncio.sleep(1.5)
            for name in ("a", "leeg/c"):
                await dav.remove(f"/{turn}/{name}")
            await dav.rename(f"/{turn}", f"/{turn}-nieuw")
        await server.kill()
        await server.start()
        async with clients(server) as connections:
            dav = connections["webdav"]
            assert await dav.list(f"/{turn}-nieuw") == {"b": 4, "leeg": None}
            assert await dav.list(f"/{turn}-nieuw/leeg") == {}
            assert await dav.get(f"/{turn}-nieuw/b") == b"data"


async def test_an_older_file_takes_the_name_of_a_removed_one(world, server):
    """For a moment both are stored under it. The removed one, being newer,
    won after a crash and took the name along; a second start read that from
    the local copy of the tree."""
    async with clients(server) as connections:
        dav = connections["webdav"]
        repo = world.repos["me/tree"]

        def stored(name: str) -> int:
            return len([p for p in repo.paths() if p.startswith(f"{name}.")])

        # Uploads and renames are committed at once, removals wait a little:
        # on a slow machine that may take another try.
        for attempt in range(10):
            await dav.put("/old", b"kept")
            await dav.put("/name", b"gone")
            async with asyncio.timeout(30):
                while not (stored("old") and stored("name")):
                    await asyncio.sleep(0.05)
            await dav.remove("/name")
            await dav.rename("/old", "/name")
            for _ in range(200):
                if stored("name") == 2:
                    break
                await asyncio.sleep(0.01)
            else:
                await dav.remove("/name")
                continue
            break
        else:
            pytest.fail("the two were never stored together")
    for _ in range(3):
        await server.kill()
        await server.start()
        async with clients(server) as connections:
            assert await connections["webdav"].get("/name") == b"kept"
            assert await connections["sftp"].list("/") == {"name": 4}
