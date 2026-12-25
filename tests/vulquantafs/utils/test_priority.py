import asyncio

import pytest

from vulquantafs.utils import priority
from vulquantafs.utils.priority import PrioritySlots


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


class TestPrioritySlots:
    async def test_background_work_leaves_half_of_the_slots(self):
        slots = PrioritySlots(4)
        await slots.acquire(True)
        await slots.acquire(True)
        third = asyncio.create_task(slots.acquire(True))
        await _settle()
        assert not third.done()
        await asyncio.wait_for(slots.acquire(), 1)
        await asyncio.wait_for(slots.acquire(), 1)
        slots.release(True)
        await asyncio.wait_for(third, 1)

    async def test_background_work_takes_less_while_clients_transfer(self):
        slots = PrioritySlots(10)
        with priority.transfer():
            for _ in range(priority.BUSY_BACKGROUND_SLOTS):
                await asyncio.wait_for(slots.acquire(True), 1)
            more = asyncio.create_task(slots.acquire(True))
            await _settle()
            assert not more.done()
        slots.release(True)
        await asyncio.wait_for(more, 1)

    async def test_a_waiting_client_goes_before_waiting_background_work(self):
        slots = PrioritySlots(1)
        await slots.acquire()
        order = []

        async def take(background):
            await slots.acquire(background)
            order.append(background)
            slots.release(background)

        tasks = [asyncio.create_task(take(True))]
        await _settle()
        tasks.append(asyncio.create_task(take(False)))
        await _settle()
        slots.release()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert order == [False, True]

    @pytest.mark.parametrize("background", [False, True])
    async def test_a_cancelled_waiter_loses_no_slot(self, background):
        slots = PrioritySlots(1)
        await slots.acquire()
        waiter = asyncio.create_task(slots.acquire(background))
        await _settle()
        # Handed over and cancelled in the same turn of the loop.
        slots.release()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await asyncio.wait_for(slots.acquire(background), 1)

    async def test_a_waiter_cancelled_before_its_turn_is_skipped(self):
        slots = PrioritySlots(1)
        await slots.acquire()
        gone = asyncio.create_task(slots.acquire())
        next_one = asyncio.create_task(slots.acquire(True))
        await _settle()
        gone.cancel()
        slots.release()
        await asyncio.wait_for(next_one, 1)
        with pytest.raises(asyncio.CancelledError):
            await gone


class TestMarking:
    async def test_tasks_inherit_the_mark(self):
        async def ask() -> bool:
            return priority.in_background()

        with priority.background():
            assert await asyncio.create_task(ask())
        assert not await asyncio.create_task(ask())

    async def test_only_the_transfers_of_clients_count(self):
        with priority.background(), priority.transfer():
            assert not priority.foreground_busy()
        with priority.transfer():
            assert priority.foreground_busy()
        assert priority.foreground_busy()  # the pause between two files
