from pathlib import Path

import pytest

from tests.system.harness import ServerProcess
from tests.system.world import World


@pytest.fixture
def world():
    with World() as world:
        yield world


@pytest.fixture
async def server(world, tmp_path: Path, request):
    process = ServerProcess(world, tmp_path, **getattr(request, "param", {}))
    try:
        await process.start()
        yield process
    except BaseException:
        print(process.tail())
        raise
    finally:
        await process.close()
        # Shown by pytest only when the test failed.
        print(process.tail(150))
