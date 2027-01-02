"""The complete server renews its GitLab token, and lives on with the new one."""

import asyncio
import shutil
import stat
import threading

from tests.system.harness import ServerProcess, webdav

TOKEN = "glpat-in-the-config"


async def test_renewed_while_running_and_kept_by_a_new_container(world, tmp_path):
    world.tokens.add(TOKEN, days=3)

    def new_server(name: str) -> ServerProcess:
        return ServerProcess(
            world,
            tmp_path / name,
            metadata="gitlab only",
            gitlab_repo={"access_token": TOKEN},
        )

    server = new_server("one")
    try:
        await server.start()
        async with webdav(server) as dav:
            async with asyncio.timeout(30):
                while TOKEN in world.tokens.active:
                    await asyncio.sleep(0.05)
            # The stores that were open already go on with the new token.
            await dav.put("/after.txt", b"renewed")
        state = server.folder / "data" / "gitlab-tokens.json"
        async with asyncio.timeout(30):
            while "renewed" not in str(world.tokens.active) or not state.exists():
                await asyncio.sleep(0.05)
        assert stat.S_IMODE(state.stat().st_mode) == 0o600
        assert await server.stop() == 0
        log = server.log.read_text()
        assert "Renewed the GitLab token of me/tree@main" in log

        # Another container with the same config and a copy of the volume.
        other = new_server("two")
        shutil.copytree(
            server.folder / "data", other.folder / "data", dirs_exist_ok=True
        )
        server = other
        await server.start()
        async with webdav(server) as dav:
            assert await dav.get("/after.txt") == b"renewed"
            await dav.put("/later.txt", b"still")
        assert await server.stop() == 0
    finally:
        await server.close()
        print(server.tail(150))
    log += server.log.read_text()
    new = world.tokens.active[-1]
    assert TOKEN not in log
    assert new not in log
    assert len(world.tokens.rotations) == 1
    assert world.tokens.families_revoked == 0


async def test_stopped_while_gitlab_takes_its_time(world, tmp_path):
    """The old token is revoked already, and the answer with the new one comes
    after the time the shutdown has."""
    world.tokens.add(TOKEN, days=3)
    revoked, answer = threading.Event(), threading.Event()

    def slow(moment):
        if moment == "after":
            revoked.set()
            answer.wait(50)

    world.tokens.on_rotate = slow
    server = ServerProcess(
        world,
        tmp_path / "one",
        metadata="gitlab only",
        gitlab_repo={"access_token": TOKEN},
        vulquantafs={"shutdown_timeout_s": 2},
    )
    try:
        await server.start()
        assert await asyncio.to_thread(revoked.wait, 30)
        stop = asyncio.create_task(server.stop())
        async with asyncio.timeout(30):
            while "waiting for the new one" not in server.log.read_text():
                await asyncio.sleep(0.05)
        assert not stop.done()
        answer.set()
        assert await stop == 0
        world.tokens.on_rotate = lambda moment: None
        await server.start()
        async with webdav(server) as dav:
            await dav.put("/after.txt", b"renewed")
        assert await server.stop() == 0
    finally:
        answer.set()
        await server.close()
        print(server.tail(150))
    assert len(world.tokens.rotations) == 1
    assert world.tokens.families_revoked == 0
