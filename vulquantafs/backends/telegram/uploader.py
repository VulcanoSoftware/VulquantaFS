import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Awaitable, List, Optional

from telethon.helpers import generate_random_long

from vulquantafs import bandwidth
from vulquantafs.config import get_config
from vulquantafs.errors import RpcTimeoutError, TechnicalError
from vulquantafs.reqres import (
    SaveBigFilePartReq,
    SaveFilePartReq,
    SaveFilePartResp,
    SendFileReq,
    SendMessageResp,
    UploadableFileMessage,
    UploadedFile,
)
from vulquantafs.utils.others import flood_wait_seconds, is_big_file

from .interface import ITDLibClient, TransportCancelledError, bounded_part

logger = logging.getLogger(__name__)

# A part that keeps failing has to give up eventually: the old unbounded,
# sleepless retry turned one broken part into a busy loop against Telegram,
# which is how a slow upload becomes a rate-limited one.
MAX_PART_ATTEMPTS = 5
RETRY_BASE_DELAY = 0.5
RETRY_MAX_DELAY = 30.0
# A dropped connection is not a broken part: the part is fine and Telegram
# is back within seconds (Telethon reconnects on its own). Five quick
# attempts use up their delays before that reconnect finishes, and failing
# the part then throws away an upload the client cannot resume -- hours of
# a multi-GB file. A part that hits only dropped connections therefore keeps
# retrying, without spending attempts, until this much time has passed.
RECONNECT_PATIENCE_S = 300.0
RECONNECT_MAX_DELAY = 5.0
# Patience with a silent Telegram once it holds the only copy of an upload of
# which at least this much has arrived.
SOLE_COPY_PATIENCE_S = 90.0
SOLE_COPY_MIN_BYTES = 32 * 1024 * 1024


@dataclass
class WorkersConfig:
    small: int = 3
    big: int = 8

    @classmethod
    def from_config(cls) -> "WorkersConfig":
        transfer = get_config().vulquantafs.transfer
        return cls(small=transfer.upload_workers_small, big=transfer.upload_workers_big)


@dataclass
class FileChunk:
    content: bytes
    file_part: int


class FileUploader:
    def __init__(
        self,
        client: ITDLibClient,
        file_msg: UploadableFileMessage,
        workers: Optional[WorkersConfig] = None,
    ):
        self.client = client
        self._file_msg = file_msg
        self._file_size = self._file_msg.get_size()
        self._file_name = self._file_msg.file_name()

        # One part size for every file. The library's heuristic drops to
        # 128 KiB below 100 MB, which quadruples the number of requests for
        # no gain -- 512 KiB is accepted for any size.
        self._chunk_size = get_config().vulquantafs.transfer.upload_part_size_bytes

        # A negative size means a live stream of unknown length; the total
        # only becomes known when the source runs dry. Those uploads follow
        # the streamed upload protocol (see ``_upload_streamed``).
        self._streamed = self._file_size < 0
        if self._streamed:
            self._total_parts = 0
        else:
            self._total_parts = (
                self._file_size + self._chunk_size - 1
            ) // self._chunk_size

        self._part_indexes: asyncio.Queue[int] = asyncio.Queue(
            maxsize=max(self._total_parts, 1)
        )

        self._workers = workers or WorkersConfig.from_config()

        self._file_id = generate_random_long()

        # Streamed uploads always go through saveBigFilePart, even when the
        # stream turns out to be smaller than 10 MB (core.telegram.org/api/files).
        self._is_big = self._streamed or is_big_file(self._file_size)
        self._read_size = 0
        self._uploaded_size = 0
        # When the last part came back, ``None`` while none has; see
        # :meth:`_store_alive`.
        self._last_part_answered: Optional[float] = None
        # Since then: how long parts waited for the upload limit, how many do
        # so now, and since when.
        self._held = 0.0
        self._holding = 0
        self._held_since = 0.0
        if file_msg.sent_before:
            # A later part of a file: Telegram confirmed the one before it a
            # moment ago, so a first silence is no sign of a dead store.
            self._last_part_answered = time.monotonic()

        self._num_workers = self._workers.big if self._is_big else self._workers.small
        self._lock = asyncio.Lock()

    async def _close(self) -> None:
        await self._file_msg.close()

    async def _read(self, length: int) -> bytes:
        return await self._file_msg.read(length)

    def _store_alive(self) -> bool:
        """Whether the store answered a part, and recently enough to matter.

        A part bound that expires is evidence of a dead store only when no
        other part came back either. The workers share one connection, and
        at this level a single dropped response is indistinguishable from a
        service that went away; failing the whole upload for it throws away
        a transfer the client cannot resume, while the parts that did come
        back prove the store is still there. The part bound is the window:
        anything answered within the last one keeps the retry budget in
        play, and a store that answered nothing at all -- or nothing for a
        whole bound -- still ends the upload immediately.
        """
        return self._silence_remaining() > 0

    def _silence_bound(self) -> float:
        """How long Telegram may stay silent before the upload is given up.

        The configured bound is short because another store can take over.
        When the other copies have dropped out of a large upload there is
        nothing to take over: giving up throws away everything sent so far,
        so a connection that hangs for a moment gets the time to recover."""
        bound = float(get_config().vulquantafs.transfer.upload_part_timeout_s)
        has_other_copy = self._file_msg.has_other_copy
        if (
            bound > 0
            and has_other_copy is not None
            and self._file_msg.sent_before + self._uploaded_size >= SOLE_COPY_MIN_BYTES
            and not has_other_copy()
        ):
            return max(bound, SOLE_COPY_PATIENCE_S)
        return bound

    def _silence_remaining(self) -> float:
        bound = self._silence_bound()
        if bound <= 0 or self._last_part_answered is None:
            return 0.0
        now = time.monotonic()
        held = self._held
        if self._holding:
            held += now - self._held_since
        return self._last_part_answered + held + bound - now

    async def _wait_for_limit(self, size: int) -> None:
        """Wait for the upload limit, which every upload shares.

        A part that waits is not being sent, so Telegram cannot prove with
        an answer to it that it is there: the clock of
        :meth:`_silence_remaining` stands still. A store that is really gone
        still ends the upload, as each part has a limited number of attempts.
        """
        if not self._holding:
            self._held_since = time.monotonic()
        self._holding += 1
        try:
            await bandwidth.UPLOAD.take(size)
        finally:
            self._holding -= 1
            if not self._holding:
                self._held += time.monotonic() - self._held_since

    def _answered(self) -> None:
        self._last_part_answered = self._held_since = time.monotonic()
        self._held = 0.0

    async def _retry_while_answering(
        self, what: str, call: Awaitable[SaveFilePartResp]
    ) -> SaveFilePartResp:
        """A timed-out part may retry only while other parts make progress.

        Its next RPC can start before the store-wide silence bound expires.
        Don't let that restart the clock: the first gap with no answers
        for a whole bound ends the upload, even during a retry.
        """
        rpc = asyncio.ensure_future(call)
        try:
            while (remaining := self._silence_remaining()) > 0:
                done, _ = await asyncio.wait({rpc}, timeout=max(remaining, 0.05))
                if done:
                    return rpc.result()
                # Another worker may have extended the deadline, or one may be
                # waiting for the upload limit, which holds the clock.
            raise RpcTimeoutError(
                f"Telegram did not answer {what} within "
                f"{self._silence_bound()}s of its last response"
            )
        finally:
            rpc.cancel()
            await asyncio.gather(rpc, return_exceptions=True)

    async def _upload_chunk(
        self, chunk: FileChunk, file_total_parts: Optional[int] = None
    ) -> None:
        what = f"part {chunk.file_part} of {self._file_name}"
        retrying_timeout = False
        dropped_since: Optional[float] = None
        drops = 0
        attempt = 0
        while True:
            attempt += 1
            # Before the bound on the part starts to run.
            await self._wait_for_limit(len(chunk.content))
            if self._is_big:
                call = bounded_part(
                    what,
                    self.client.save_big_file_part(
                        SaveBigFilePartReq(
                            file_id=self._file_id,
                            bytes=chunk.content,
                            file_part=chunk.file_part,
                            file_total_parts=(
                                self._total_parts
                                if file_total_parts is None
                                else file_total_parts
                            ),
                        )
                    ),
                )
            else:
                call = bounded_part(
                    what,
                    self.client.save_file_part(
                        SaveFilePartReq(
                            file_id=self._file_id,
                            bytes=chunk.content,
                            file_part=chunk.file_part,
                        )
                    ),
                )
            try:
                rsp = (
                    await self._retry_while_answering(what, call)
                    if retrying_timeout
                    else await call
                )

                if not rsp.success:
                    raise TechnicalError(f"Unexpected response: {rsp}")

                self._answered()
                self._uploaded_size += len(chunk.content)
                return

            except Exception as e:
                if isinstance(e, TransportCancelledError):
                    now = time.monotonic()
                    if dropped_since is None:
                        dropped_since = now
                    if now - dropped_since < RECONNECT_PATIENCE_S:
                        # Not an attempt: the part never reached a live
                        # connection. Wait for the reconnect and send it again.
                        attempt -= 1
                        # Short waits: the reconnect takes seconds, and the
                        # sooner the part is sent again the sooner the
                        # client sees its acknowledgements move.
                        delay = min(RETRY_BASE_DELAY * 2**drops, RECONNECT_MAX_DELAY)
                        drops += 1
                        logger.warning(
                            f"Connection dropped while uploading part "
                            f"{chunk.file_part} for {self._file_name}: {e}, "
                            f"retrying in {delay:.1f}s"
                        )
                        await asyncio.sleep(delay)
                        continue
                else:
                    dropped_since = None
                retrying_timeout |= isinstance(e, RpcTimeoutError)
                if retrying_timeout and not self._store_alive():
                    # The store stayed silent for the whole part bound and
                    # nothing came back to say otherwise: it is
                    # unresponsive, not flaky. Retrying against the same
                    # dead connection burns the SFTP client's patience --
                    # its write acknowledgements are frozen while every
                    # worker is stuck -- before the write can fail over to a
                    # mirror store, so let the failure travel now. A store
                    # that is still answering other parts is covered by the
                    # retry budget below instead.
                    raise

                if attempt == MAX_PART_ATTEMPTS:
                    logger.error(
                        f"Giving up on part {chunk.file_part} for {self._file_name} "
                        f"after {attempt} attempts: {e}"
                    )
                    raise

                if (wait := flood_wait_seconds(e)) is not None:
                    delay = float(wait)
                else:
                    delay = min(RETRY_BASE_DELAY * 2 ** (attempt - 1), RETRY_MAX_DELAY)

                logger.warning(
                    f"Error uploading part {chunk.file_part} for {self._file_name}: "
                    f"{e}, attempt={attempt}/{MAX_PART_ATTEMPTS}, "
                    f"retrying in {delay:.1f}s"
                )
                while delay > 0:
                    pause = delay
                    if retrying_timeout:
                        pause = min(delay, self._silence_remaining())
                        if pause <= 0:
                            raise
                    await asyncio.sleep(pause)
                    delay -= pause

    def _done_reading(self) -> bool:
        return self._read_size >= self._file_size

    async def _upload_next_part(self, part: int) -> int:
        async with self._lock:
            if self._done_reading():
                return 0
            size_to_read = min(self._file_size - self._read_size, self._chunk_size)
            content = await self._read(size_to_read)
            if len(content) != size_to_read:
                raise TechnicalError(
                    f"Premature EOF uploading {self._file_name}: read "
                    f"{self._read_size + len(content)} of {self._file_size} bytes"
                )
            self._read_size += len(content)

        await self._upload_chunk(FileChunk(content=content, file_part=part))
        return size_to_read

    async def _cancelled(self) -> bool:
        if tt := self._file_msg.task_tracker:
            return await tt.cancelled()
        return False

    async def upload(self) -> int:
        await self._file_msg.open()

        if self._streamed:
            size = await self._upload_streamed()
            await self._close()
            return size

        for i in range(self._total_parts):
            await self._part_indexes.put(i)

        async def create_worker(worker_id: int) -> bool:
            while True:
                if await self._cancelled():
                    logger.warning(
                        f"Task uploading for {self._file_name} was cancelled. Worker {worker_id} exiting."
                    )
                    return False

                try:
                    part_size = await self._upload_next_part(
                        self._part_indexes.get_nowait()
                    )
                except asyncio.QueueEmpty:
                    logger.debug(
                        f"[Worker {worker_id}] No more parts to upload for {self._file_name}. Worker exiting."
                    )
                    return True
                logger.debug(
                    f"[Worker {worker_id}] {self._uploaded_size * 100 / self._file_size}% uploaded. file_id={self._file_id} file_name={self._file_name}"
                )
                if (tt := self._file_msg.task_tracker) and part_size > 0:
                    await tt.update_progress(size_delta=part_size)

        workers = [
            asyncio.create_task(create_worker(worker_id))
            for worker_id in range(self._num_workers)
        ]
        try:
            await asyncio.gather(*workers)
        except BaseException:
            # One dead part makes the whole file_id unusable, so the other
            # workers should stop feeding it instead of uploading into a
            # file that can never be sent.
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise

        await self._close()
        return self._file_size

    async def _upload_streamed(self) -> int:
        """Upload a stream whose length is unknown until it ends.

        This follows the streamed upload protocol from the official API
        documentation (core.telegram.org/api/files, "Streamed uploads"):
        buffer ``part_size`` bytes -- or less when the stream ends -- and
        upload each part immediately, always through
        ``upload.saveBigFilePart``. Every part but the last is saved with
        ``file_total_parts = -1``; the last one carries
        ``file_total_parts = ceil(total_stream_size / part_size)`` and is
        saved only after every other part is in, so the server can
        finalize the file.

        One part is always held back until the next read proves that more
        data follows, so the stream ending exactly on a part boundary
        makes the held part the last one instead of sending an empty
        part: FILE_PART_EMPTY is on Telegram's error list, and the docs
        do not promise that an empty part finalizes a file. Only a
        completely empty stream saves nothing, exactly like a known-size
        empty file.
        """
        queue: asyncio.Queue[Optional[FileChunk]] = asyncio.Queue(
            maxsize=self._num_workers
        )
        worker_failed = asyncio.Event()
        # What took the first worker down. It is the upload's real failure,
        # so it is what the caller has to see -- a bail-out message of our
        # own would hide the part bound or the store's error from the log
        # and from the write's failover path.
        worker_failure: List[BaseException] = []

        async def worker() -> None:
            try:
                while True:
                    if await self._cancelled():
                        logger.warning(
                            f"Task uploading for {self._file_name} was cancelled. "
                            f"Streamed worker exiting."
                        )
                        return
                    chunk = await queue.get()
                    if chunk is None:
                        return
                    await self._upload_chunk(chunk, file_total_parts=-1)
                    if tt := self._file_msg.task_tracker:
                        await tt.update_progress(size_delta=len(chunk.content))
            except Exception as ex:
                if not worker_failure:
                    worker_failure.append(ex)
                worker_failed.set()
                raise

        workers = [
            asyncio.create_task(worker(), name=f"streamed-upload-{self._file_name}")
            for _ in range(self._num_workers)
        ]

        async def feed(chunk: Optional[FileChunk]) -> None:
            # A full queue waits for a worker to take from it; workers that
            # all stopped (cancelled or failed) never will, so bail out
            # instead of blocking on the queue forever.
            while True:
                if worker_failure:
                    raise worker_failure[0]
                if all(w.done() for w in workers):
                    if chunk is None:
                        return
                    raise TechnicalError(
                        f"Upload of {self._file_name} stopped before the "
                        f"stream was consumed"
                    )
                try:
                    queue.put_nowait(chunk)
                    return
                except asyncio.QueueFull:
                    await asyncio.sleep(0.05)

        total = 0
        index = 0
        held: Optional[bytes] = None
        tail: Optional[bytes] = None
        reader: Optional[asyncio.Task] = None
        # A worker that dies while this loop waits in ``_read`` must end
        # the upload, not sit unretrieved until the source produces
        # something again: the SFTP client's writes stay unacknowledged,
        # so nothing here proves the failure on its own. The next read
        # races the worker-failure event, and the failing side decides.
        failure_watcher = asyncio.create_task(worker_failed.wait())
        try:
            while True:
                if await self._cancelled():
                    # Nothing more goes to the server after a cancel, not
                    # even the part held back for the boundary check.
                    held = None
                    break
                reader = asyncio.create_task(self._read(self._chunk_size))
                done, _ = await asyncio.wait(
                    {reader, failure_watcher},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if failure_watcher in done:
                    raise worker_failure[0]
                content = reader.result()
                if not content:
                    break
                total += len(content)
                if held is not None:
                    # The read that just came back proves the held part
                    # has a successor, so it can go to the workers now.
                    await feed(FileChunk(content=held, file_part=index))
                    index += 1
                    held = None
                if len(content) < self._chunk_size:
                    # The stream ran dry mid-part: this short part is the
                    # last one and carries the real total.
                    tail = content
                    break
                held = content
            if not await self._cancelled():
                for _ in workers:
                    await feed(None)
                await asyncio.gather(*workers)
            if await self._cancelled():
                held = tail = None
        finally:
            # An aborted uploader must never wait for space in a dead
            # worker's queue, and must reap every worker exception.
            children = [failure_watcher, *workers]
            if reader is not None:
                children.append(reader)
            for child in children:
                if not child.done() and not child.cancelling():
                    child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            # A worker's error is kept in ``worker_failure`` and in its task,
            # and its traceback holds the worker's frame (and this uploader):
            # drop those references, or the failed upload's parts stay
            # alive in a cycle until a full garbage collection.
            children.clear()
            workers.clear()
            worker_failure.clear()
            reader = None
            # ``done`` (and the pending set beside it) hold the finished
            # reader and the watcher, whose error -- a failed read of the
            # source -- is the one raised through this frame.
            done = _ = set()
            # ``child`` is left at the last task of the loop above (always
            # bound: the watcher is in the list).
            del failure_watcher, child

        last = tail if tail is not None else held
        if last is not None:
            await self._upload_chunk(
                FileChunk(content=last, file_part=index), file_total_parts=index + 1
            )
            if tt := self._file_msg.task_tracker:
                await tt.update_progress(size_delta=len(last))
            index += 1

        self._file_size = total
        self._total_parts = index
        # Nothing was saved for an empty stream, so the send must use the
        # small-file constructor, exactly as a known-size empty file does.
        self._is_big = total > 0
        return total

    def get_uploaded_file(self) -> UploadedFile:
        return UploadedFile(
            id=self._file_id,
            parts=self._total_parts,
            name=self._file_name,
            big=self._is_big,
        )

    async def send(self, chat_id: int, caption: str = "") -> SendMessageResp:
        logger.debug(
            f"Sending file {self._file_name} ({self._file_id}) to chat {chat_id}"
        )

        req = SendFileReq(
            chat=chat_id,
            file=self.get_uploaded_file(),
            name=self._file_name,
            caption=caption,
        )

        if self._is_big:
            return await self.client.send_big_file(req)
        return await self.client.send_small_file(req)
