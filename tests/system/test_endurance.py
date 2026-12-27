"""Hours of ordinary work: does the server keep needing more?

Runs only with ``VULQUANTAFS_ENDURANCE_MINUTES`` set, as the nightly workflow
does. Everything that is uploaded is removed again, so whatever still grows
after the first part of the run is a leak.
"""

import asyncio
import os
import random
import statistics
import time
from pathlib import Path

import pytest

from tests.system.harness import ServerProcess, clients, queue_is_empty
from tests.system.world import DOWN_SILENT

MINUTES = float(os.environ.get("VULQUANTAFS_ENDURANCE_MINUTES", "0"))


@pytest.mark.skipif(not MINUTES, reason="VULQUANTAFS_ENDURANCE_MINUTES is not set")
@pytest.mark.parametrize(
    "server", [{"env": {"MALLOC_ARENA_MAX": "2"}}], indirect=True, ids=[""]
)
async def test_nothing_keeps_growing(world, server: ServerProcess):
    rng = random.Random(11)
    world.telegram.delay = world.discord.delay = (0.0, 0.02)
    world.telegram.flaky = world.discord.flaky = world.github.flaky = 0.01
    memory, handles = [], []
    ends = time.monotonic() + MINUTES * 60
    turn = 0
    while time.monotonic() < ends:
        turn += 1
        # New connections every time: closing those has to free them too.
        async with clients(server) as connections:

            async def work(client, folder: str) -> None:
                await client.mkdir(folder)
                files = {
                    f"{folder}/{i}": rng.randbytes(
                        rng.choice([0, 100, 50_000, 600_000, 2_000_000])
                    )
                    for i in range(12)
                }
                for path, data in files.items():
                    await client.put(path, data)
                assert len(await client.list(folder)) == len(files)
                for path, data in files.items():
                    assert await client.get(path) == data
                await client.put(f"{folder}/0", b"again")
                await client.rename(f"{folder}/0", f"{folder}/renamed")
                for path in (*list(files)[1:], f"{folder}/renamed"):
                    await client.remove(path)
                await client.rmdir(folder)

            async def outage() -> None:
                if turn % 20 == 0:
                    service = rng.choice([world.telegram, world.discord])
                    service.down = DOWN_SILENT
                    await asyncio.sleep(6)
                    service.down = None

            async with asyncio.TaskGroup() as group:
                group.create_task(outage())
                for name, client in connections.items():
                    for i in range(3):
                        group.create_task(work(client, f"/{name}{i}"))
        assert server.process is not None
        memory.append(server.memory_mb())
        handles.append(len(list(Path(f"/proc/{server.process.pid}/fd").iterdir())))
    await queue_is_empty(server)
    quarter = max(1, len(memory) // 4)
    early = statistics.median(memory[quarter : 2 * quarter] or memory)
    late = statistics.median(memory[-quarter:])
    print(f"{turn} turns; memory {early:.0f} -> {late:.0f} MB, files {handles[-1]}")
    assert late < early * 1.15 + 30, memory[:: max(1, len(memory) // 60)]
    assert handles[-1] < max(handles[: 2 * quarter]) + 20
