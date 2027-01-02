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

    async def test_an_empty_new_file_is_journaled(self, ops, mocker):
        """It was the only upload that a restart could lose."""
        ops.touch = mocker.AsyncMock()
        handle = WriteHandle(
            ops, "/file.bin", buffer_max_bytes=1024, create_empty_on_close=True
        )
        await handle.close()
        ops.touch.assert_awaited_once_with("/file.bin", journal_file_ref=True)

    @pytest.mark.parametrize("exists", [True, False])
    async def test_a_refused_write_changes_nothing(self, ops, mocker, exists):
        """CLOSE took the handle for an upload of an empty file."""
        ops.touch, ops.truncate = mocker.AsyncMock(), mocker.AsyncMock()
        handle = WriteHandle(
            ops,
            "/file.bin",
            buffer_max_bytes=1024,
            max_gap_bytes=16,
            create_empty_on_close=not exists,
            truncate_on_close=exists,
        )
        with pytest.raises(TechnicalError):
            await handle.write(17, b"x")
        await handle.close()
        ops.truncate.assert_not_called()
        ops.touch.assert_not_called()
        assert ops.uploaded == {}

    async def test_a_write_that_came_too_late_ends_the_upload(self, ops):
        handle = WriteHandle(ops, "/file.bin", buffer_max_bytes=1024)
        await handle.write(0, b"hello")
        with pytest.raises(TechnicalError):
            await handle.write(0, b"J")
        await handle.close()
        assert ops.uploaded == {}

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


class TestBrokenDownload:
    async def test_a_stream_that_stops_is_an_error_and_not_the_end(self, mocker):
        handle = ReadHandle(make_ops(mocker), "/f", "f", len(CONTENT) + 10)
        await handle.read(len(CONTENT) - 5, 5)
        with pytest.raises(TechnicalError, match="ended after"):
            await handle.read(len(CONTENT), 5)

    async def test_the_read_after_an_error_opens_the_stream_again(self, mocker):
        ops = make_ops(mocker)
        good = ops.download.side_effect

        async def failing(path, begin, end, as_name):
            async def stream():
                raise TechnicalError("away")
                yield b""

            return stream()

        ops.download.side_effect = failing
        handle = ReadHandle(ops, "/f", "f", len(CONTENT))
        with pytest.raises(TechnicalError):
            await handle.read(0, 10)
        ops.download.side_effect = good

        assert await handle.read(0, 10) == CONTENT[:10]


class TestChangingAnExistingFile:
    """Opened without TRUNC: a resumed upload, or a change in the middle."""

    @pytest.fixture
    def stored(self):
        return {}

    @pytest.fixture
    def handle(self, mocker, stored):
        ops = make_ops(mocker)

        async def upload(stream, size, remote):
            stored[remote] = b"".join([c async for c in stream])

        ops.upload_from_stream = upload

        async def original():
            return ReadHandle(ops, "/f", "f", len(CONTENT))

        return WriteHandle(ops, "/f", buffer_max_bytes=1024, original=original)

    async def test_a_resumed_upload_keeps_what_was_there(self, handle, stored):
        await handle.write(len(CONTENT), b"more")
        await handle.write(len(CONTENT) + 4, b" still")
        await handle.close()
        assert stored["/f"] == CONTENT + b"more still"

    async def test_pipelined_writes_may_arrive_end_first(self, handle, stored):
        await handle.write(len(CONTENT), b"tail")
        await handle.write(0, b"N" * len(CONTENT))
        await handle.close()
        assert stored["/f"] == b"N" * len(CONTENT) + b"tail"

    @pytest.mark.parametrize("name", ["RESUME_AFTER", "_max_gap_bytes"])
    async def test_a_long_resumed_upload_is_not_kept_back(
        self, mocker, handle, stored, name
    ):
        # Streamed once it is clear, and never refused for being far ahead.
        end = len(CONTENT)
        if name == "RESUME_AFTER":
            mocker.patch(f"vulquantafs.app.sftp.handles.{name}", 8)
        else:
            handle._max_gap_bytes = end + 6
        for i in range(5):
            await handle.write(end + 4 * i, b"%04d" % i)
        assert handle._pos == end + 20
        await handle.close()
        assert stored["/f"] == CONTENT + b"00000001000200030004"

    async def test_the_size_when_closed(self, handle):
        assert await handle.size_when_closed() == len(CONTENT)
        await handle.write(0, b"XYZ")
        assert await handle.size_when_closed() == len(CONTENT)
        await handle.write(len(CONTENT), b"more")
        assert await handle.size_when_closed() == len(CONTENT) + 4

    async def test_a_change_in_the_middle_keeps_the_rest(self, handle, stored):
        await handle.write(100, b"XYZ")
        await handle.close()
        assert stored["/f"] == CONTENT[:100] + b"XYZ" + CONTENT[103:]

    async def test_a_change_at_the_start_keeps_the_tail(self, handle, stored):
        await handle.write(0, b"XYZ")
        await handle.close()
        assert stored["/f"] == b"XYZ" + CONTENT[3:]

    async def test_a_gap_past_the_old_end_is_zeros(self, handle, stored):
        await handle.write(len(CONTENT) + 3, b"end")
        await handle.close()
        assert stored["/f"] == CONTENT + b"\0\0\0end"

    async def test_an_old_file_that_cannot_be_read_fails_the_upload(
        self, mocker, handle, stored
    ):
        async def away():
            raise TechnicalError("away")

        handle._open_original = away
        await handle.write(0, b"XYZ")
        with pytest.raises(TechnicalError):
            await handle.close()
        assert stored == {}
        assert handle._task is None or handle._task.done()
