"""The breather that keeps in-loop walks from starving the loop.

A long synchronous walk on the event loop is what froze the last test
run's FileZilla transfers: the whole-tree walks never handed the
scheduler a turn, so the heartbeat and every session went silent for
seconds. The breather must yield exactly on the slice boundary, count
honestly across resumes, and never yield for a one-entry walk.
"""

from unittest.mock import patch

from vulquantafs.utils import cooperative
from vulquantafs.utils.cooperative import COOPERATIVE_YIELD_EVERY, LoopBreather


async def test_the_breather_yields_on_the_slice_boundary():
    yields = []

    async def sleep_recorder(delay):
        yields.append(delay)

    with patch.object(cooperative.asyncio, "sleep", sleep_recorder):
        breather = LoopBreather(every=3)
        for _ in range(6):
            await breather.breathe()

    # One entry over two full slices: two turns handed to the loop.
    assert len(yields) == 2
    assert all(delay == 0 for delay in yields)


async def test_a_single_entry_walk_never_yields():
    with patch.object(cooperative.asyncio, "sleep") as sleep:
        breather = LoopBreather(every=8)
        for _ in range(7):
            await breather.breathe()

    sleep.assert_not_awaited()


def test_the_default_slice_comes_from_the_module_constant():
    breather = LoopBreather()
    assert breather._every == COOPERATIVE_YIELD_EVERY
    assert breather._every >= 1
