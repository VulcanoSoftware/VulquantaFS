import asyncio
import errno
import os

import pytest

from vulquantafs.app.sftp.handles import (
    SEEK_DATA,
    SEEK_FORWARD_THRESHOLD,
    SEEK_HOLE,
    ReadHandle,
    WriteHandle,
)
from vulquantafs.core import Ops
from vulquantafs.core.model import FileStat
from vulquantafs.errors import FileOrDirectoryDoesNotExist, TechnicalError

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


class TestUploadThatFailsAfterItsLastByte:
    """A confirmation that fails once the file is in place is not a failure."""

    @pytest.fixture
    def ops(self, mocker):
        ops = mocker.Mock(spec=Ops)
        ops.in_tree = {}

        def stat_file(path):
            if path not in ops.in_tree:
                raise FileOrDirectoryDoesNotExist(path)
            return mocker.Mock(
                stat=FileStat(size=ops.in_tree[path], created_at=1, modified_at=1)
            )

        async def upload_from_stream(stream, size, remote):
            data = b"".join([chunk async for chunk in stream])
            ops.in_tree[remote] = len(data) if ops.lands else ops.in_tree.get(remote)
            raise TechnicalError("Telegram did not answer the descriptor within 15s")

        ops.lands = True
        ops.stat_file = mocker.Mock(side_effect=stat_file)
        ops.upload_from_stream = mocker.AsyncMock(side_effect=upload_from_stream)
        return ops

    async def test_a_new_file_that_landed_is_reported_as_written(self, ops, caplog):
        handle = WriteHandle(ops, "/new.bin", buffer_max_bytes=1024)
        await handle.write(0, b"hello world")
        await handle.close()  # no error: the client must not retry
        assert "reporting it as written" in caplog.text

    async def test_a_file_that_failed_to_land_is_still_an_error(self, ops):
        ops.lands = False
        handle = WriteHandle(ops, "/new.bin", buffer_max_bytes=1024)
        await handle.write(0, b"hello world")
        with pytest.raises(TechnicalError):
            await handle.close()

    async def test_an_existing_file_of_the_same_size_is_never_taken_for_the_new_one(
        self, ops
    ):
        ops.in_tree["/old.bin"] = 11
        handle = WriteHandle(ops, "/old.bin", buffer_max_bytes=1024)
        await handle.write(0, b"hello world")
        with pytest.raises(TechnicalError):
            await handle.close()

    async def test_a_file_of_another_size_is_not_accepted(self, ops):
        async def upload_from_stream(stream, size, remote):
            [chunk async for chunk in stream]
            ops.in_tree[remote] = 3  # something else is there
            raise TechnicalError("boom")

        ops.upload_from_stream = ops.upload_from_stream.__class__(
            side_effect=upload_from_stream
        )
        handle = WriteHandle(ops, "/new.bin", buffer_max_bytes=1024)
        await handle.write(0, b"hello world")
        with pytest.raises(TechnicalError):
            await handle.close()
