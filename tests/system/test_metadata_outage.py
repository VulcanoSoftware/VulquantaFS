"""The metadata stores go away while files and folders change, and the server
is killed on top. GitLab above all, which has more ways to do so."""

import asyncio
import shutil
import time
from typing import Dict

import pytest

from tests.system.harness import Refused, clients, queue_is_empty
from tests.system.world import DOWN_REFUSES, DOWN_SILENT, DOWN_STORAGE, World

BACKUP = "replication-queue-backup.b64"
LIMITED = "limited"
TROUBLE = [DOWN_REFUSES, DOWN_SILENT, DOWN_STORAGE, LIMITED]


def trouble(world: World, kind: str | None, away: str = "gitlab") -> None:
    if away == "github":
        world.github.down = kind
        return
    world.gitlab.limited = 1.0 if kind == LIMITED else 0.0
    world.gitlab.down = None if kind == LIMITED else kind


async def check(server, files: Dict[str, bytes], folders: set[str]) -> None:
    async with clients(server) as connections:
        for client in connections.values():
            for folder in folders:
                names = {
                    p.rsplit("/", 1)[1]: len(data)
                    for p, data in files.items()
                    if p.rsplit("/", 1)[0] == folder
                }
                assert await client.list(folder or "/") == names, folder
            for path, data in files.items():
                assert await client.get(path) == data, path


def lose_data(server) -> None:
    shutil.rmtree(server.folder / "data")
    (server.folder / "data").mkdir()


async def in_step(server, trees: list, files: Dict[str, bytes]) -> None:
    """Until every one of the ``trees`` has it all, and nothing waits here."""
    copies = server.folder / "data" / "trees"
    ends = time.monotonic() + 60
    while True:
        # Placeholders are only needed for folders without a file.
        held = [
            {
                p
                for p in tree.paths()
                if not p.rsplit("/", 1)[-1].startswith(".") and p != BACKUP
            }
            for tree in trees
        ]
        apart = set.union(*held) - set.intersection(*held)
        waiting = [*copies.glob("*")]
        if not apart and not waiting and len(held[0]) == len(files):
            return
        assert time.monotonic() < ends, (sorted(apart), waiting, sorted(held[0]))
        await asyncio.sleep(0.2)


BOTH = "github, copy on gitlab"
CASES = [
    *(
        (layout, "gitlab", kind)
        for layout in (BOTH, "gitlab", "gitlab only")
        for kind in TROUBLE
    ),
    *(
        (layout, "github", kind)
        for layout in (BOTH, "github")
        for kind in (DOWN_REFUSES, DOWN_SILENT)
    ),
]


@pytest.mark.parametrize(
    "server, away, kind",
    [
        pytest.param({"metadata": layout}, away, kind, id=f"{layout}-{away}-{kind}")
        for layout, away, kind in CASES
    ],
    indirect=["server"],
)
async def test_nothing_is_lost_while_a_store_is_away(
    world, server, away, kind, request
):
    layout = request.node.callspec.params["server"]["metadata"]
    # What holds the whole tree by itself, with the service it is on.
    trees = {
        "github": [(world.repos["me/tree"], world.github)],
        "gitlab only": [(world.projects["me/tree"], world.gitlab)],
    }.get(
        layout,
        [
            (world.repos["me/tree"], world.github),
            (world.projects["me/tree"], world.gitlab),
        ],
    )
    files: Dict[str, bytes] = {}
    async with clients(server) as connections:
        for folder in ("/voor", "/weg", "/om"):
            await connections["webdav"].mkdir(folder)
        for i, client in enumerate([*connections.values()] * 4):
            for folder in ("/voor", "/weg", "/om"):
                await client.put(f"{folder}/{i}", b"%d" % i * 1000)
        files = {
            f"{f}/{i}": b"%d" % i * 1000 for f in ("/voor", "/om") for i in range(8)
        }
        await asyncio.sleep(2)
        trouble(world, kind, away)

        # Confirmed, so it has to stay, GitLab or not.
        async def change(protocol: str) -> None:
            client = connections[protocol]
            first = 0 if protocol == "webdav" else 1
            for i in range(first, 8, 2):
                files[f"/voor/{protocol}-{i}"] = data = b"new" * (i + 1) * 100
                await client.put(f"/voor/{protocol}-{i}", data)
            files[f"/voor/{protocol}-leeg"] = b""
            await client.put(f"/voor/{protocol}-leeg", b"")
            await client.put(f"/voor/{protocol}-toch-niet", b"no")
            await client.remove(f"/voor/{protocol}-toch-niet")
            files[f"/voor/{first}"] = b"over"
            await client.put(f"/voor/{first}", b"over")
            files[f"/voor/{protocol}"] = files.pop(f"/voor/{first + 2}")
            await client.rename(f"/voor/{first + 2}", f"/voor/{protocol}")
            del files[f"/voor/{first + 4}"]
            await client.remove(f"/voor/{first + 4}")

        async with asyncio.TaskGroup() as group:
            for protocol in connections:
                group.create_task(change(protocol))
        dav, ssh = connections["webdav"], connections["sftp"]
        await dav.rmdir("/weg")
        await ssh.rename("/om", "/omgedoopt")
        await dav.mkdir("/erbij")
        await ssh.mkdir("/erbij/dieper")
        await ssh.put("/erbij/dieper/x", b"in a new folder")
        await dav.rename("/erbij", "/verplaatst")
        await dav.copy("/omgedoopt/0", "/verplaatst/kopie")
        await dav.mkdir("/erbij")
        await dav.mkdir("/toch-niet")
        await ssh.rmdir("/toch-niet")
    for path in [p for p in files if p.startswith("/om/")]:
        files[path.replace("/om/", "/omgedoopt/")] = files.pop(path)
    files["/verplaatst/dieper/x"] = b"in a new folder"
    files["/verplaatst/kopie"] = files["/omgedoopt/0"]
    top = {"voor", "omgedoopt", "erbij", "verplaatst"}
    folders = {"/voor", "/omgedoopt", "/erbij", "/verplaatst/dieper"}

    async def holds() -> None:
        await check(server, files, folders)
        async with clients(server) as connections:
            dav = connections["webdav"]
            assert (await dav.list("/")).keys() == top
            assert (await dav.list("/verplaatst")).keys() == {"dieper", "kopie"}

    # Killed while GitLab is away, and again right when it is back with
    # what it had before all this.
    await server.kill()
    await server.start()
    await holds()
    await server.kill()
    trouble(world, None, away)
    await server.start()
    await holds()
    async with clients(server):
        await queue_is_empty(server)
    await in_step(server, [tree for tree, _ in trees], files)
    assert await server.stop() == 0

    # Each of them has caught up, so it is enough by itself.
    for _, service in trees:
        lose_data(server)
        for _, other in trees:
            other.down = None if other is service else DOWN_REFUSES
        await server.start()
        await holds()
        await server.kill()


@pytest.mark.parametrize("kind", TROUBLE)
@pytest.mark.parametrize(
    "server", [{"metadata": "gitlab only"}], indirect=True, ids=[""]
)
async def test_without_another_store_nothing_is_confirmed_in_vain(world, server, kind):
    files = {"/a": b"before", "/b": b"before"}
    async with clients(server) as connections:
        for path, data in files.items():
            await connections["webdav"].put(path, data)
        trouble(world, kind)
        for name, client in connections.items():
            for i in range(3):
                try:
                    await client.put(f"/{name}{i}", b"new")
                    files[f"/{name}{i}"] = b"new"
                except Refused:
                    pass
        for path, client in zip(("/a", "/b"), connections.values()):
            assert await client.get(path) == b"before"
    await server.kill()
    trouble(world, None)
    await server.start()
    async with clients(server) as connections:
        for path, data in files.items():
            assert await connections["webdav"].get(path) == data
        # And everything works again, also under the names that were refused.
        for name, client in connections.items():
            for i in range(3):
                files[f"/{name}{i}"] = b"again"
                await client.put(f"/{name}{i}", b"again")
    await in_step(server, [world.projects["me/tree"]], files)
    assert await server.stop() == 0
    lose_data(server)
    await server.start()
    await check(server, files, {""})
