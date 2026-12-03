import asyncio
import errno
import os
import subprocess
import sys

import pytest

from vulquantafs.app.sftp import handles as handles_module
from vulquantafs.app.sftp.handles import (
    MAX_CONCURRENT_UPLOADS,
    SEEK_DATA,
    SEEK_FORWARD_THRESHOLD,
    SEEK_HOLE,
    ReadHandle,
    WriteHandle,
)
from vulquantafs.core import Ops
from vulquantafs.errors import TechnicalError

CONTENT = bytes(range(256)) * 64  # 16 KiB of easily verifiable data


def make_ops(mocker, content: bytes = CONTENT, chunk_size: int = 1024):
    """An ``Ops`` mock whose ``download`` streams ``content`` from an offset."""
    ops = mocker.Mock(spec=Ops)

    async def download(path, begin, end, as_name):
        stop = len(content) if end < 0 else min(len(content), end + 1)

        async def stream():
            for start in range(begin, stop, chunk_size):
                yield content[start : min(start + chunk_size, stop)]

        return stream()

    ops.download = mocker.AsyncMock(side_effect=download)
    return ops


class TestReadHandle:
    @pytest.fixture
    def ops(self, mocker):
        return make_ops(mocker)

    @pytest.fixture
    def handle(self, ops):
        return ReadHandle(ops, "/file.bin", "file.bin", len(CONTENT))

    async def test_reads_sequentially_across_chunks(self, handle, ops):
        received = b""
        offset = 0
        while chunk := await handle.read(offset, 3000):
            received += chunk
            offset += len(chunk)

        assert received == CONTENT
        assert ops.download.await_count == 1

    async def test_read_returns_at_most_the_requested_size(self, handle):
        assert await handle.read(0, 10) == CONTENT[:10]

    async def test_read_past_the_end_signals_eof(self, handle):
        assert await handle.read(len(CONTENT), 10) == b""

    async def test_read_of_zero_bytes_is_empty(self, handle):
        assert await handle.read(0, 0) == b""

    async def test_backward_seek_reopens_the_stream(self, handle, ops):
        await handle.read(0, 4096)
        assert await handle.read(100, 16) == CONTENT[100:116]

        assert ops.download.await_count == 2
        assert ops.download.await_args.args[1] == 100

    async def test_small_forward_gap_reads_through(self, handle, ops):
        await handle.read(0, 16)
        assert await handle.read(2048, 16) == CONTENT[2048:2064]

        assert ops.download.await_count == 1

    async def test_large_forward_gap_reopens_the_stream(self, mocker):
        content = b"x" * (4 * SEEK_FORWARD_THRESHOLD)
        ops = make_ops(mocker, content, chunk_size=SEEK_FORWARD_THRESHOLD)
        handle = ReadHandle(ops, "/big.bin", "big.bin", len(content))

        await handle.read(0, 16)
        offset = 2 * SEEK_FORWARD_THRESHOLD
        assert len(await handle.read(offset, 16)) == 16

        assert ops.download.await_count == 2
        assert ops.download.await_args.args[1] == offset

    async def test_close_is_idempotent(self, handle):
        await handle.read(0, 16)
        await handle.close()
        await handle.close()


class TestSparseRangeProbing:
    """Clients walk a transfer source with SEEK_DATA/SEEK_HOLE first."""

    @pytest.fixture
    def handle(self, mocker):
        return ReadHandle(make_ops(mocker), "/file.bin", "file.bin", len(CONTENT))

    def test_the_whole_file_reads_as_one_data_region(self, handle):
        assert handle.seek(0, SEEK_DATA) == 0
        assert handle.seek(0, SEEK_HOLE) == len(CONTENT)

    def test_probing_from_the_middle(self, handle):
        assert handle.seek(100, SEEK_DATA) == 100
        assert handle.seek(100, SEEK_HOLE) == len(CONTENT)

    def test_probing_past_the_end_reports_no_more_data(self, handle):
        with pytest.raises(OSError) as excinfo:
            handle.seek(len(CONTENT), SEEK_DATA)

        assert excinfo.value.errno == errno.ENXIO

    def test_ordinary_seeking_is_not_offered(self, handle):
        with pytest.raises(OSError) as excinfo:
            handle.seek(0, os.SEEK_SET)

        assert excinfo.value.errno == errno.ESPIPE


class TestWriteHandle:
    @pytest.fixture
    def ops(self, mocker):
        """``Ops`` mock that drains the upload stream the way the real one does."""
        ops = mocker.Mock(spec=Ops)
        ops.uploaded = {}

        async def upload_from_stream(stream, size, remote):
            data = b"".join([chunk async for chunk in stream])
            assert size == -1 or len(data) == size
            ops.uploaded[remote] = data
            ops.upload_sizes = getattr(ops, "upload_sizes", {})
            ops.upload_sizes[remote] = size

        ops.upload_from_stream = mocker.AsyncMock(side_effect=upload_from_stream)
        return ops

    async def test_sequential_writes_are_uploaded_in_order(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"hello ")
        await handle.write(6, b"world")
        await handle.close()

        assert ops.uploaded == {"/file.bin": b"hello world"}

    async def test_out_of_order_writes_land_at_their_offset(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(6, b"world")
        await handle.write(0, b"hello ")
        await handle.close()

        assert ops.uploaded["/file.bin"] == b"hello world"

    async def test_sparse_writes_are_zero_filled(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(4, b"tail")
        await handle.close()

        assert ops.uploaded["/file.bin"] == b"\x00\x00\x00\x00tail"

    async def test_payload_larger_than_the_spool_is_uploaded_intact(self, ops):
        payload = bytes(range(256)) * 512  # 128 KiB, well past the spool limit
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, payload)
        await handle.close()

        assert ops.uploaded["/file.bin"] == payload

    async def test_close_without_any_write_uploads_nothing(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.close()

        ops.upload_from_stream.assert_not_awaited()

    async def test_abort_uploads_nothing(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"partial")
        await handle.abort()

        ops.upload_from_stream.assert_not_awaited()

    @pytest.mark.parametrize("payload", [b"", b"partial"])
    async def test_aborting_a_new_file_does_not_create_it(self, ops, mocker, payload):
        ops.touch = mocker.AsyncMock()
        handle = WriteHandle(
            ops, "/file.bin", buffer_max_bytes=1024, create_empty_on_close=True
        )
        await handle.write(0, payload)
        await handle.abort()
        await handle.close()

        ops.touch.assert_not_called()
        assert ops.uploaded == {}

    async def test_an_aborted_upload_of_a_preexisting_file_keeps_it(self, ops, mocker):
        ops.rm_file = mocker.AsyncMock()
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.abort()

        ops.rm_file.assert_not_called()

    async def test_close_after_abort_does_not_upload(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"partial")
        await handle.abort()
        await handle.close()

        ops.upload_from_stream.assert_not_awaited()

    async def test_write_after_close_is_rejected(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.close()

        with pytest.raises(ValueError):
            await handle.write(0, b"late")

    async def test_sequential_writes_stream_with_unknown_size(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"hello ")
        await handle.write(6, b"world")
        await handle.close()

        assert ops.upload_sizes == {"/file.bin": -1}

    async def test_upload_runs_while_the_client_is_still_writing(self, ops, mocker):
        # The store sees the first write before the client is done.
        seen = []

        async def upload_from_stream(stream, size, remote):
            async for chunk in stream:
                seen.append(chunk)

        ops.upload_from_stream = mocker.AsyncMock(side_effect=upload_from_stream)

        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"first")
        await asyncio.sleep(0.05)
        assert seen == [b"first"]

        await handle.write(5, b"second")
        await handle.close()
        assert b"".join(seen) == b"firstsecond"

    async def test_a_write_beyond_the_max_gap_fails_the_upload(self, ops):
        handle = WriteHandle(
            ops, "/file.bin", buffer_max_bytes=1024, max_gap_bytes=1024
        )
        await handle.write(0, b"start")

        with pytest.raises(Exception):
            await handle.write(2048, b"far ahead")

    async def test_write_behind_streamed_bytes_fails(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"already streamed")

        with pytest.raises(Exception):
            await handle.write(2, b"backwards")

    async def test_a_rewrite_of_staged_bytes_lands_before_anything_streams(self, ops):
        # Nothing has been streamed yet, so the second write may still
        # overwrite the staged bytes in place.
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(6, b"world")
        await handle.write(6, b"WORLD")
        await handle.write(0, b"hello ")
        await handle.close()

        assert ops.uploaded["/file.bin"] == b"hello WORLD"

    async def test_upload_failure_fails_the_writes(self, ops, mocker):
        async def upload_from_stream(stream, size, remote):
            async for _ in stream:
                break
            await stream.aclose()
            raise TechnicalError("store is down")

        ops.upload_from_stream = mocker.AsyncMock(side_effect=upload_from_stream)

        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"data")
        await asyncio.sleep(0.05)

        with pytest.raises(TechnicalError):
            await handle.write(4, b"more")
        with pytest.raises(TechnicalError):
            await handle.close()


class TestUploadSlotPacing:
    """Streaming uploads may not all push bytes into the stores at once.

    A backend outage lets hundreds of handles reach their upload phase
    together; without a cap, that convoy of open senders and buffers
    starves a small host's event loop. Uploads beyond the cap wait for a
    free slot before contacting the stores.
    """

    async def test_an_upload_beyond_the_cap_waits_for_a_free_slot(self, mocker):
        ops = mocker.Mock(spec=Ops)
        ops.uploaded = {}
        first_running = asyncio.Event()
        release_first = asyncio.Event()
        second_started = asyncio.Event()

        async def upload_from_stream(stream, size, remote):
            if remote == "/first.bin":
                first_running.set()
                await release_first.wait()
            data = b"".join([chunk async for chunk in stream])
            ops.uploaded[remote] = data
            if remote == "/second.bin":
                second_started.set()

        ops.upload_from_stream = mocker.AsyncMock(side_effect=upload_from_stream)
        mocker.patch.object(handles_module, "_UPLOAD_SLOTS", asyncio.Semaphore(1))

        first = WriteHandle(ops, "/first.bin", buffer_max_bytes=1024)
        await first.write(0, b"one")
        await asyncio.wait_for(first_running.wait(), 5)

        second = WriteHandle(ops, "/second.bin", buffer_max_bytes=1024)
        await second.write(0, b"two")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(second_started.wait(), 0.2)

        release_first.set()
        await first.close()
        await second.close()

        assert ops.uploaded == {"/first.bin": b"one", "/second.bin": b"two"}

    async def test_a_finished_upload_frees_its_slot_for_the_next_one(self, mocker):
        ops = mocker.Mock(spec=Ops)
        ops.uploaded = {}

        async def upload_from_stream(stream, size, remote):
            ops.uploaded[remote] = b"".join([chunk async for chunk in stream])

        ops.upload_from_stream = mocker.AsyncMock(side_effect=upload_from_stream)
        mocker.patch.object(handles_module, "_UPLOAD_SLOTS", asyncio.Semaphore(1))

        for index in range(3):
            handle = WriteHandle(ops, f"/file-{index}.bin", buffer_max_bytes=1024)
            await handle.write(0, b"data")
            await handle.close()

        assert len(ops.uploaded) == 3

    def test_the_default_cap_is_the_module_constant(self):
        # The live semaphore is shared with every other test, so its
        # remaining value says nothing; a fresh interpreter reads the
        # wiring as shipped.
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import vulquantafs.app.sftp.handles as handles\n"
                "print(handles._UPLOAD_SLOTS._value, handles.MAX_CONCURRENT_UPLOADS)\n",
            ],
            capture_output=True,
            text=True,
            check=True,
        )

        assert probe.stdout.split() == ["8", "8"]


class TestWriteHandleCancellation:
    """A request the transport tears down must take the upload task with it.

    asyncssh serves SFTP requests one by one and an in-flight ``write`` or
    ``close`` is only ever cancelled from the outside (the event loop's
    shutdown, a cancelled session task), never by the client dropping the
    session. If such a cancellation left the upload task running, every
    abandoned attempt would keep its store write slots -- and the tee
    branches that upload alongside it -- for as long as the task lives,
    until later attempts started queueing up behind it.
    """

    @pytest.fixture
    def ops(self, mocker):
        ops = mocker.Mock(spec=Ops)
        return ops

    async def test_a_cancelled_write_stops_the_upload_task(self, ops, mocker):
        release = asyncio.Event()

        async def upload_from_stream(stream, size, remote):
            # Never consume: the one-slot queue stays full and the next
            # write blocks on its acknowledgement, as against a store
            # that stopped accepting bytes.
            await release.wait()

        ops.upload_from_stream = mocker.AsyncMock(side_effect=upload_from_stream)
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"data")
        blocked = asyncio.create_task(handle.write(4, b"more"))
        for _ in range(1000):
            await asyncio.sleep(0)
            if not blocked.done():
                break
        assert not blocked.done()

        blocked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocked
        task = handle._task
        assert task is not None
        await asyncio.gather(task, return_exceptions=True)

        # The torn-down write cancelled the upload task instead of
        # leaving it running with the store's write slot.
        assert task.cancelled()
        release.set()

    async def test_a_cancelled_close_stops_the_upload_task(self, ops, mocker):
        release = asyncio.Event()

        async def upload_from_stream(stream, size, remote):
            async for _ in stream:
                pass
            # The stream ended, but the upload is still "finalizing".
            await release.wait()

        ops.upload_from_stream = mocker.AsyncMock(side_effect=upload_from_stream)
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"data")
        closer = asyncio.create_task(handle.close())
        for _ in range(1000):
            await asyncio.sleep(0)
            if not closer.done():
                break
        assert not closer.done()

        closer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closer
        release.set()
        task = handle._task
        assert task is not None
        await asyncio.gather(task, return_exceptions=True)

        # A handle whose close was torn down cancelled its task directly;
        # a task that merely kept running to the end would not be
        # cancelled ("_abort_locked" returns early on the closed flag).
        assert task.cancelled()

        with pytest.raises(ValueError):
            await handle.write(0, b"late")
