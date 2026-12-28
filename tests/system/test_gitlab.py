"""GitLab goes away while files change, and the server is killed on top."""

import asyncio
from typing import Dict

import pytest

from tests.system.harness import Refused, clients, queue_is_empty
from tests.system.world import DOWN_REFUSES, DOWN_SILENT, DOWN_STORAGE, World

LIMITED = "limited"
TROUBLE = [DOWN_REFUSES, DOWN_SILENT, DOWN_STORAGE, LIMITED]


def trouble(world: World, kind: str | None) -> None:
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
    for leftover in (server.folder / "data").iterdir():
        if leftover.is_file():
            leftover.unlink()


async def in_step(world: World, files: Dict[str, bytes]) -> None:
    """Until GitLab holds the same tree as GitHub."""
    async with asyncio.timeout(60):
        while True:
            lab, hub = (
                {p for p in repo.paths() if not p.startswith(".")}
                for repo in (world.projects["me/tree"], world.repos["me/tree"])
            )
            if lab == hub and len(lab) >= len(files):
                return
            await asyncio.sleep(0.2)


@pytest.mark.parametrize("kind", TROUBLE)
@pytest.mark.parametrize(
    "server, primary",
    [({"metadata": "github, copy on gitlab"}, False), ({"metadata": "gitlab"}, True)],
    indirect=["server"],
    ids=["copy", "primary"],
)
async def test_nothing_is_lost_while_gitlab_is_away(world, server, primary, kind):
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
        trouble(world, kind)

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
        # Folders change on the primary at once: without it that is refused,
        # and then nothing has changed.
        top = {"voor", "om", "weg"}
        for change_folder, old, new in (
            (connections["webdav"].rmdir, "weg", None),
            (connections["sftp"].rename, "om", "omgedoopt"),
            (connections["webdav"].mkdir, None, "erbij"),
        ):
            try:
                await change_folder(*(f"/{name}" for name in (old, new) if name))
            except Refused:
                assert primary
                continue
            top = top - {old} | ({new} if new else set())
    if "weg" in top:
        files |= {f"/weg/{i}": b"%d" % i * 1000 for i in range(8)}
    if "omgedoopt" in top:
        for path in [p for p in files if p.startswith("/om/")]:
            files[path.replace("/om/", "/omgedoopt/")] = files.pop(path)
    folders = {f"/{name}" for name in top}

    async def holds() -> None:
        await check(server, files, folders)
        async with clients(server) as connections:
            dav = connections["webdav"]
            found = (await dav.list("/")).keys()
            # Only the files of a removed folder are in the local journal. The
            # folder itself may come back when the primary missed that.
            if primary and "weg" in found - top:
                assert await dav.list("/weg") == {}
                await dav.rmdir("/weg")
                found = found - {"weg"}
            assert found == top

    # Killed while GitLab is away, and again right when it is back with
    # what it had before all this.
    await server.kill()
    await server.start()
    await holds()
    await server.kill()
    trouble(world, None)
    await server.start()
    await holds()
    async with clients(server):
        await queue_is_empty(server)
    await in_step(world, files)
    assert await server.stop() == 0

    # GitLab has caught up, so it is enough by itself, and so is the other.
    for other in (world.github, world.gitlab):
        lose_data(server)
        other.down = DOWN_REFUSES
        await server.start()
        await holds()
        await server.kill()
        other.down = None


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
    assert await server.stop() == 0
    lose_data(server)
    await server.start()
    await check(server, files, {""})
