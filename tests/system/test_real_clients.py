"""Programs other people wrote, against the whole server.

``rclone`` copies, compares and synchronises like any user of it, and
``litmus`` is the compliance suite for WebDAV servers. Skipped where they are
not installed, unless ``VULQUANTAFS_REQUIRE_CLIENTS`` is set (as in CI).
"""

import asyncio
import os
import random
import re
import shutil
import signal
from pathlib import Path
from typing import Dict

import pytest

from tests.system.harness import FILESYSTEM, PASSWORD, USER, ServerProcess, clients

# What litmus asks for and this server does differently, on purpose: a folder
# that exists already counts as created, because parallel transfers into a new
# folder all start by making it.
DIFFERENT = {"mkcol_again"}


def program(name: str) -> str:
    found = os.environ.get(f"{name.upper()}_PROGRAM") or shutil.which(name)
    if found is None:
        if os.environ.get("VULQUANTAFS_REQUIRE_CLIENTS"):
            pytest.fail(f"{name} is not installed")
        pytest.skip(f"{name} is not installed")
    return found


async def run(*command: str, env: Dict[str, str], cwd: Path, ok: bool = True) -> str:
    process = await asyncio.create_subprocess_exec(
        *command,
        env={**os.environ, **env},
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        out = (await asyncio.wait_for(process.communicate(), 240))[0].decode()
    finally:
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
    if ok:
        assert process.returncode == 0, f"{command}: {out[-3000:]}"
    return out


async def test_litmus(server: ServerProcess, tmp_path: Path):
    out = await run(
        program("litmus"),
        "-k",
        f"http://127.0.0.1:{server.http}/webdav/{FILESYSTEM}/",
        USER,
        PASSWORD,
        # Not its other two: locks are only pretended here, and properties of
        # the client's own are not stored.
        env={"TESTS": "basic copymove http"},
        cwd=tmp_path,
        ok=False,
    )
    assert out.count("summary for") == 3, out
    failed = set(re.findall(r"\d+\. (\w+)\.* +FAIL", out))
    assert failed <= DIFFERENT, out


def make_tree(folder: Path, rng: random.Random) -> None:
    names = ["gewoon.txt", "met spatie", "é 日本 😀.bin", "#?&+%20.x", "[1] (2).a'b"]
    for i in range(12):
        below = folder / f"map {i % 4}" / ("diep/er" if i % 3 == 0 else "") / str(i)
        below.mkdir(parents=True)
        for name in names:
            size = rng.choice([0, 1, 1000, 70_000, 300_000])
            (below / name).write_bytes(rng.randbytes(size))
    (folder / "groot.bin").write_bytes(rng.randbytes(5_300_000))


@pytest.mark.parametrize("remote", ["dav", "ssh"])
async def test_rclone(world, server: ServerProcess, tmp_path: Path, remote: str):
    rclone = program("rclone")
    rng = random.Random(3)
    world.telegram.delay = world.discord.delay = (0.0, 0.03)
    env = {"RCLONE_CONFIG": str(tmp_path / "none.conf"), "RCLONE_RETRIES": "1"}
    hidden = (await run(rclone, "obscure", PASSWORD, env=env, cwd=tmp_path)).strip()
    for name, settings in {
        "dav": {
            "type": "webdav",
            "url": f"http://127.0.0.1:{server.http}/webdav/{FILESYSTEM}",
            "vendor": "other",
        },
        "ssh": {
            "type": "sftp",
            "host": "127.0.0.1",
            "port": str(server.sftp),
            "shell_type": "none",
        },
    }.items():
        for key, value in {**settings, "user": USER, "pass": hidden}.items():
            env[f"RCLONE_CONFIG_{name}_{key}".upper()] = value
    there = "dav:werk" if remote == "dav" else f"ssh:/{FILESYSTEM}/werk"
    other = f"ssh:/{FILESYSTEM}/werk" if remote == "dav" else "dav:werk"
    here = tmp_path / "bron"
    make_tree(here, rng)

    async def same() -> None:
        # Every byte, over both protocols, and nothing that is only there.
        for where in (there, other):
            await run(
                rclone, "check", "--download", str(here), where, env=env, cwd=tmp_path
            )

    await run(rclone, "copy", "--transfers=8", str(here), there, env=env, cwd=tmp_path)
    await same()

    # Changed, removed, renamed and new files, and a folder that disappears.
    files = sorted(p for p in here.rglob("*") if p.is_file())
    for path in rng.sample(files, 15):
        path.write_bytes(rng.randbytes(rng.choice([0, 10, 400_000])))
    for path in rng.sample(files, 10):
        path.unlink()
    left = [p for p in files if p.exists()]
    for i, path in enumerate(rng.sample(left, 8)):
        path.rename(path.with_name(f"hernoemd {i}"))
    shutil.rmtree(here / "map 2")
    await run(
        rclone,
        "sync",
        "--ignore-times",
        "--transfers=8",
        str(here),
        there,
        env=env,
        cwd=tmp_path,
    )
    await same()

    big = (here / "groot.bin").read_bytes()
    for options, expected in {
        ("--offset", "1048570", "--count", "20"): big[1048570:1048590],
        ("--tail", "300"): big[-300:],
    }.items():
        copy = tmp_path / "stuk"
        command = f'"{rclone}" cat {" ".join(options)} "{there}/groot.bin" > "{copy}"'
        await run("sh", "-c", command, env=env, cwd=tmp_path)
        assert copy.read_bytes() == expected

    await run(rclone, "moveto", there, f"{there}-2", env=env, cwd=tmp_path)
    async with clients(server) as connections:
        assert "werk" not in await connections["webdav"].list("/")
    await run(rclone, "purge", f"{there}-2", env=env, cwd=tmp_path)
    async with clients(server) as connections:
        assert await connections["sftp"].list("/") == {}
