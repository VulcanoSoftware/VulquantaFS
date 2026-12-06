"""The cap on simultaneous streaming uploads.

A backend outage that lets hundreds of SFTP handles stream at once is a
convoy: each upload holds a sender, staged buffers and background tasks,
and the whole host stalls. The semaphore in ``handles`` bounds that, and
these tests hold the upload inside the slot so the cap can be observed
from the outside.
"""

import asyncio
from unittest.mock import Mock

import pytest

from vulquantafs.app.sftp.handles import MAX_CONCURRENT_UPLOADS, WriteHandle
from vulquantafs.core import Ops
from vulquantafs.errors import TechnicalError

MIB = 1024 * 1024


class GatedOps:
    """An ``Ops`` whose uploads park inside their slot until released."""

    def __init__(self, fail: bool = False):
        self.inside = 0
        self.peak = 0
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.finished = 0
        self.fail = fail

    def as_mock(self) -> Mock:
        ops = Mock(spec=Ops)

        async def upload_from_stream(stream, size, remote):
            self.inside += 1
            self.peak = max(self.peak, self.inside)
            if self.inside >= MAX_CONCURRENT_UPLOADS:
                self.started.set()
            try:
                await self.gate.wait()
                async for _ in stream:
                    pass
                if self.fail:
                    raise TechnicalError("store refused")
                self.finished += 1
            finally:
                self.inside -= 1

        ops.upload_from_stream = upload_from_stream
        return ops


def make_handle(ops: GatedOps, name: str) -> WriteHandle:
    return WriteHandle(ops.as_mock(), name, buffer_max_bytes=8 * MIB)


async def upload(handle: WriteHandle) -> None:
    await handle.write(0, b"payload")
    await handle.close()


class TestUploadSlots:
    def test_the_cap_is_eight(self):
        assert MAX_CONCURRENT_UPLOADS == 8

    async def test_no_more_than_the_cap_uploads_run_at_once(self):
        ops = GatedOps()
        handles = [
            make_handle(ops, f"/f{i}") for i in range(MAX_CONCURRENT_UPLOADS + 4)
        ]

        tasks = [asyncio.create_task(upload(handle)) for handle in handles]
        await asyncio.wait_for(ops.started.wait(), timeout=5)
        # Give the surplus uploads every chance to enter a slot they should
        # not get.
        await asyncio.sleep(0.05)

        assert ops.inside == MAX_CONCURRENT_UPLOADS
        assert not any(task.done() for task in tasks)

        ops.gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)

        assert ops.peak == MAX_CONCURRENT_UPLOADS
        assert ops.finished == len(handles)
        assert ops.inside == 0

    async def test_a_waiting_upload_takes_the_slot_that_frees(self):
        ops = GatedOps()
        handles = [
            make_handle(ops, f"/f{i}") for i in range(MAX_CONCURRENT_UPLOADS + 1)
        ]

        tasks = [asyncio.create_task(upload(handle)) for handle in handles]
        await asyncio.wait_for(ops.started.wait(), timeout=5)

        ops.gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)

        # The extra upload ran, but never alongside more than the cap.
        assert ops.finished == MAX_CONCURRENT_UPLOADS + 1
        assert ops.peak == MAX_CONCURRENT_UPLOADS

    async def test_a_second_wave_fits_in_the_same_slots(self):
        ops = GatedOps()
        ops.gate.set()

        for wave in range(2):
            handles = [
                make_handle(ops, f"/wave{wave}-{i}")
                for i in range(MAX_CONCURRENT_UPLOADS)
            ]
            await asyncio.wait_for(
                asyncio.gather(*[upload(handle) for handle in handles]), timeout=10
            )

        assert ops.finished == 2 * MAX_CONCURRENT_UPLOADS
        assert ops.peak == MAX_CONCURRENT_UPLOADS

    async def test_a_failed_upload_gives_its_slot_back(self):
        failing = GatedOps(fail=True)
        failing.gate.set()
        with pytest.raises(TechnicalError):
            await upload(make_handle(failing, "/broken"))

        healthy = GatedOps()
        healthy.gate.set()

        await asyncio.wait_for(upload(make_handle(healthy, "/fine")), timeout=5)

        assert healthy.finished == 1

    async def test_the_slots_are_shared_by_the_module_not_per_handle(self):
        ops = GatedOps()
        handles = [make_handle(ops, f"/f{i}") for i in range(MAX_CONCURRENT_UPLOADS)]

        tasks = [asyncio.create_task(upload(handle)) for handle in handles]
        await asyncio.wait_for(ops.started.wait(), timeout=5)

        assert ops.inside == MAX_CONCURRENT_UPLOADS
        ops.gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)

    async def test_a_slot_is_held_only_while_the_upload_runs(self):
        ops = GatedOps()
        ops.gate.set()
        handle = make_handle(ops, "/once")

        await asyncio.wait_for(upload(handle), timeout=5)

        assert ops.inside == 0
        # A closed handle does not keep a slot on a second close.
        await handle.close()
        assert ops.inside == 0


class TestSlotSemaphore:
    async def test_the_semaphore_belongs_to_the_running_loop(self):
        from vulquantafs.app.sftp.handles import upload_slots

        assert upload_slots() is upload_slots()
        assert upload_slots() is not asyncio.Semaphore(MAX_CONCURRENT_UPLOADS)

    async def test_a_new_loop_gets_a_new_semaphore(self):
        import vulquantafs.app.sftp.handles as handles

        first = handles.upload_slots()
        # Pretend the process restarted its loop: the same call must not
        # hand back a semaphore that is bound to the loop that is gone.
        handles._upload_slots_loop = None
        second = handles.upload_slots()

        assert second is not first

    async def test_a_full_semaphore_blocks_the_next_upload(self):
        from vulquantafs.app.sftp.handles import upload_slots

        slots = upload_slots()
        for _ in range(MAX_CONCURRENT_UPLOADS):
            await slots.acquire()

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(slots.acquire(), timeout=0.05)

        for _ in range(MAX_CONCURRENT_UPLOADS):
            slots.release()
