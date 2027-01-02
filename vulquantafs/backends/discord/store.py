"""The Discord store: one channel, addressed through a pool of bots.

Discord differs from Telegram in four ways that shape this class:

* a message carries at most a few tens of megabytes, so ``upload``
  partitions files into many small parts and buffers one part at a time;
* a bot may send 2000 characters of text, so a file descriptor that does
  not fit is sent as a small JSON attachment ("overflow") and read back
  transparently;
* there is no server-side copy, so ``copy_within`` re-uploads and
  ``copy_from`` always reports that the caller has to re-upload;
* a bot may edit its own messages only (a channel admin right does not
  extend to other bots' posts, unlike Telegram), so an edit has to be
  made by the bot that sent the message: the store remembers who sent
  what and looks the author up for messages from before its start.

Adapted from the dcfs project (Apache 2.0, see NOTICE).
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from itertools import cycle
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    List,
    Optional,
    Sequence,
)

from lru import LRU  # type: ignore

from vulquantafs import bandwidth
from vulquantafs.backends.base import IStore, StoreCapabilities, make_store_key
from vulquantafs.errors import MessageNotFound, TechnicalError
from vulquantafs.reqres import (
    DownloadFileResp,
    FileMessageFromStream,
    MessageResp,
    MessageRespWithDocument,
    SentFileMessage,
    UploadableFileMessage,
    aclose_content,
)
from vulquantafs.utils import priority
from vulquantafs.utils.message_cache import channel_cache

from .client import DiscordBotAPI, SentMessage, is_transient

logger = logging.getLogger(__name__)

BACKEND_NAME = "discord"
KEY_PREFIX = "dc"

# Bots may send this much text per message; Nitro does not raise it.
MAX_TEXT_CHARS = 2000

# Descriptor texts above the limit travel as this attachment, marked by
# the caption so a reader knows to open it.
OVERFLOW_FILENAME = "overflow.json"
OVERFLOW_CAPTION = "VULQUANTAFS_OVERFLOW"

# Captions written before the rebrand; keep reading them.
_LEGACY_OVERFLOW_CAPTIONS = frozenset({"TGDCFS_OVERFLOW"})
_OVERFLOW_CAPTIONS = _LEGACY_OVERFLOW_CAPTIONS | {OVERFLOW_CAPTION}

# Reads a part in this many bytes at a time while buffering it.
READ_CHUNK = 1024 * 1024
# How long the first attempt to send a part waits for Discord's answer: this,
# and the time the bytes take over a slow line that other transfers share.
UPLOAD_ANSWER_S = 30.0
UPLOAD_SLOWEST_BPS = 100 * 1024

# A live upload can have all its WRITEs acknowledged before the final
# Discord attachments have been accepted. Bound that tail per file,
# without shrinking the bot pool available to other files.
LIVE_PARTS_IN_FLIGHT = 2

# Discord's error code for an edit of a message another user sent.
CANNOT_EDIT_FOREIGN_MESSAGE = 50005

# How many message ids the store remembers the sending bot of. Descriptor
# messages, the ones that get edited, are few; content parts are many and
# are rarely edited, and a forgotten entry only costs one lookup.
AUTHOR_CACHE_SIZE = 16384


def is_foreign_message_error(ex: Exception) -> bool:
    """Whether Discord refused an edit because another user sent the message."""
    return (
        getattr(ex, "status", None) == 403
        and getattr(ex, "code", None) == CANNOT_EDIT_FOREIGN_MESSAGE
    )


class DiscordStore(IStore):
    def __init__(
        self,
        bots: Sequence[DiscordBotAPI],
        channel_id: int,
        key: Optional[str] = None,
        max_part_bytes: int = 10_000_000,
        delete_on_remove: bool = False,
        max_retries: int = 10,
        retry_interval: float = 5.0,
        max_concurrent_uploads: int = 3,
        max_concurrent_downloads: int = 3,
    ):
        IStore.__init__(self, key or make_store_key(KEY_PREFIX, str(channel_id)))
        if not bots:
            raise ValueError("A Discord store needs at least one bot")
        self._bots = list(bots)
        self._bots_cycle = cycle(self._bots)
        self.channel_id = channel_id
        self._max_part_bytes = max_part_bytes
        self._delete_on_remove = delete_on_remove
        self._max_retries = max_retries
        self._retry_interval = retry_interval
        self._upload_slots = priority.PrioritySlots(max_concurrent_uploads)
        self._download_slots = asyncio.Semaphore(max_concurrent_downloads)
        self._max_concurrent_downloads = max_concurrent_downloads
        # Message id -> the bot that sent it, for edits (see the module doc).
        self._authors = LRU(AUTHOR_CACHE_SIZE)  # type: LRU[int, DiscordBotAPI]

    @property
    def backend(self) -> str:
        return BACKEND_NAME

    @property
    def caps(self) -> StoreCapabilities:
        return StoreCapabilities(
            max_part_bytes=self._max_part_bytes,
            max_text_chars=MAX_TEXT_CHARS,
            supports_server_copy=False,
            supports_edit_media=True,
            supports_bulk_delete=True,
            delete_age_limit_days=14,
        )

    @property
    def next_bot(self) -> DiscordBotAPI:
        return next(self._bots_cycle)

    # -- retries -----------------------------------------------------------

    async def _retry(self, what: str, action):
        """Run ``action()`` again on transient failures, with backoff."""
        last: Optional[Exception] = None
        try:
            for attempt in range(1, self._max_retries + 1):
                try:
                    return await action()
                except Exception as ex:
                    if not is_transient(ex):
                        raise
                    last = ex
                    delay = min(self._retry_interval * attempt, 60.0)
                    logger.warning(
                        f"{what} in Discord store {self.key} failed ({ex}); "
                        f"attempt {attempt}/{self._max_retries}, retrying in "
                        f"{delay:.0f}s"
                    )
                    await asyncio.sleep(delay)
            raise TechnicalError(
                f"{what} in Discord store {self.key} failed after "
                f"{self._max_retries} attempts: {last}"
            ) from last
        finally:
            # However this ends (success, failure, cancelled mid-backoff):
            # the kept error's traceback holds this frame and with it
            # ``action`` -- an upload's whole part. Without letting go, the
            # pair stays alive until a full garbage collection.
            last = None

    # -- who sent what -----------------------------------------------------

    async def _send(
        self, what: str, action: Callable[[DiscordBotAPI], Awaitable[SentMessage]]
    ) -> SentMessage:
        """Send with the next bot of the pool and remember it as the author.

        Each attempt takes the next bot, so a retry after a rate limit
        lands on another connection; the bot of the attempt that went
        through is the one that may edit the message later.
        """
        used: List[DiscordBotAPI] = []

        async def attempt() -> SentMessage:
            bot = self.next_bot
            used.append(bot)
            return await action(bot)

        sent = await self._retry(what, attempt)
        self._authors[sent.message_id] = used[-1]
        return sent

    async def _author_bot(
        self, message_id: int, refresh: bool = False
    ) -> DiscordBotAPI:
        """The bot that sent ``message_id``, the only one that may edit it.

        Messages this process sent are remembered; any other message is
        fetched once and its author matched against the pool. A message
        whose author is not in the pool anymore (the token was removed
        from the configuration) cannot be edited by anyone here, so it
        is reported as not found: callers replace a missing message
        with a fresh copy, which is the only way forward.
        """
        if not refresh and (known := self._authors.get(message_id)) is not None:
            return known
        author = await self._retry(
            f"author of {message_id}",
            lambda: self.next_bot.get_author_id(self.channel_id, message_id),
        )
        for bot in self._bots:
            if bot.user_id == author:
                self._authors[message_id] = bot
                return bot
        logger.warning(
            f"Discord message {message_id} in store {self.key} was sent by user "
            f"{author}, which is none of the configured bots; it cannot be edited "
            f"and is replaced by a fresh message"
        )
        raise MessageNotFound(message_id=message_id)

    async def _edit(
        self,
        what: str,
        message_id: int,
        action: Callable[[DiscordBotAPI], Awaitable[Any]],
    ) -> Any:
        """Run an edit of ``message_id`` with the bot that sent it.

        Should Discord still refuse the edit as another user's message
        (the remembered author was wrong), the author is looked up again
        and the edit tried once more with that bot.
        """
        bot = await self._author_bot(message_id)
        try:
            return await self._retry(what, lambda: action(bot))
        except Exception as ex:
            if not is_foreign_message_error(ex):
                raise
        bot = await self._author_bot(message_id, refresh=True)
        return await self._retry(what, lambda: action(bot))

    # -- text messages -----------------------------------------------------

    @bandwidth.unmetered
    async def send_text(self, message: str) -> int:
        cache = channel_cache(self.channel_id).id
        if len(message) <= MAX_TEXT_CHARS:
            sent = await self._send(
                "send_text", lambda bot: bot.send_text(self.channel_id, message)
            )
        else:
            sent = await self._send(
                "send_text (overflow)",
                lambda bot: bot.send_file(
                    self.channel_id,
                    message.encode("utf-8"),
                    OVERFLOW_FILENAME,
                    caption=OVERFLOW_CAPTION,
                ),
            )
        cache[sent.message_id] = MessageResp(
            message_id=sent.message_id, text=message, document=None
        )
        return sent.message_id

    @bandwidth.unmetered
    async def edit_message_text(self, message_id: int, message: str) -> int:
        cache = channel_cache(self.channel_id).id
        if len(message) <= MAX_TEXT_CHARS:
            mid = await self._edit(
                "edit_message_text",
                message_id,
                lambda bot: bot.edit_text(self.channel_id, message_id, message),
            )
        else:
            mid = await self._edit(
                "edit_message_text (overflow)",
                message_id,
                lambda bot: bot.edit_file(
                    self.channel_id,
                    message_id,
                    message.encode("utf-8"),
                    OVERFLOW_FILENAME,
                    caption=OVERFLOW_CAPTION,
                ),
            )
        cache[mid] = MessageResp(message_id=mid, text=message, document=None)
        return mid

    @bandwidth.unmetered
    async def _resolve_overflow(self, message: MessageResp) -> MessageResp:
        """Replace the overflow marker with the descriptor text it stands for."""
        if message.text not in _OVERFLOW_CAPTIONS or message.document is None:
            return message
        chunks, _ = await self.next_bot.download(
            self.channel_id, message.message_id, 0, -1
        )
        data = bytearray()
        async for chunk in chunks:
            data.extend(chunk)
        # The document stays: content validation looks for it, and the
        # text is what descriptor reads look for.
        return MessageResp(
            message_id=message.message_id,
            text=data.decode("utf-8"),
            document=message.document,
        )

    async def get_messages(self, ids: list[int]) -> list[Optional[MessageResp]]:
        cache = channel_cache(self.channel_id).id
        # Answered from here and not from the cache, which holds a limited
        # number of messages: a large file has more parts than that.
        found = dict(zip(ids, cache.gets(ids)))
        missing = [mid for mid, msg in found.items() if msg is None]
        if missing:
            fetched = await self._retry(
                "get_messages",
                lambda: self.next_bot.get_messages(self.channel_id, missing),
            )
            for mid, message in zip(missing, fetched):
                if message is not None:
                    resolved = await self._resolve_overflow(message)
                    # An edit in the meantime left something newer there.
                    found[mid] = cache.get(mid) or resolved
                    cache[mid] = found[mid]
        return [found[mid] for mid in ids]

    async def search_messages(self, search: str) -> list[MessageResp]:
        # Discord offers no message search to bots; nothing above this
        # layer depends on it.
        return []

    # -- documents ---------------------------------------------------------

    async def _read_part(self, file_msg: UploadableFileMessage, limit: int) -> bytes:
        """Buffer up to ``limit`` bytes of the message, yielding between reads."""
        data = bytearray()
        while len(data) < limit:
            chunk = await file_msg.read(min(READ_CHUNK, limit - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            # Let the gateway heartbeat and other transfers run.
            await asyncio.sleep(0)
        return bytes(data)

    async def _send_part(self, data: bytes, name: str) -> SentFileMessage:
        # A connection that died without a word is only noticed after minutes,
        # while a client waits. Longer for each further attempt: a line that
        # is merely slow must get there in the end.
        patience = UPLOAD_ANSWER_S + len(data) / UPLOAD_SLOWEST_BPS

        async def send(bot: DiscordBotAPI) -> SentMessage:
            nonlocal patience
            allowed, patience = patience, patience * 2
            try:
                async with bandwidth.timeout(allowed):
                    return await bot.send_file(self.channel_id, data, name)
            except TimeoutError as ex:
                raise TimeoutError(
                    str(ex) or f"no answer within {allowed:.0f}s"
                ) from ex

        sent = await self._send(f"upload of {name}", send)
        # Discord's POST response already identifies and sizes the
        # attachment. A queued heal may validate hundreds of these
        # messages immediately after upload: don't GET all of them again.
        if sent.document is not None:
            channel_cache(self.channel_id).id[sent.message_id] = MessageResp(
                message_id=sent.message_id, text="", document=sent.document
            )
        return SentFileMessage(message_id=sent.message_id, size=len(data))

    async def _send_part_with_slot(
        self, data: bytes, name: str, unstarted: List[int], background: bool
    ) -> SentFileMessage:
        """Send one part with the upload slot ``upload`` acquired for it and
        release the slot afterwards. ``unstarted`` counts the tasks that
        hold a slot but have not run yet: one cancelled before its first
        step never reaches its ``finally``, so ``upload`` releases for it."""
        unstarted[0] -= 1
        try:
            return await self._send_part(data, name)
        finally:
            self._upload_slots.release(background)

    async def upload(self, file_msg: UploadableFileMessage) -> List[SentFileMessage]:
        """Send ``file_msg`` as parts of at most ``max_part_bytes``.

        Parts are read sequentially (the message is a stream) and sent
        with bounded concurrency; the result is in file order. A part is
        read only once a slot is free for it, so at most
        ``max_concurrent_uploads`` parts are in memory. A live stream also
        limits its per-file backlog so a late client CLOSE doesn't wait
        for an entire bot pool's worth of bytes. How long a slow upload may
        hold up a client that is served by another store as well is the
        tee's business: only it knows how the others are doing.
        """
        await file_msg.open()
        file_name = file_msg.file_name()
        size = file_msg.get_size()
        tasks: List[asyncio.Task[SentFileMessage]] = []
        unstarted = [0]
        background = file_msg.background or priority.in_background()
        try:
            index = 0
            remaining = size
            while True:
                if size < 0 and index >= LIVE_PARTS_IN_FLIGHT:
                    await tasks[index - LIVE_PARTS_IN_FLIGHT]
                limit = self._max_part_bytes
                if size >= 0:
                    limit = min(limit, remaining)
                await self._upload_slots.acquire(background)
                try:
                    data = await self._read_part(file_msg, limit) if limit > 0 else b""
                except BaseException:
                    self._upload_slots.release(background)
                    raise
                if not data and (index > 0 or size < 0):
                    self._upload_slots.release(background)
                    break
                index += 1
                unstarted[0] += 1
                tasks.append(
                    asyncio.create_task(
                        self._send_part_with_slot(
                            data,
                            f"[part{file_msg.first_part + index - 1}]{file_name}",
                            unstarted,
                            background,
                        )
                    )
                )
                remaining -= len(data)
                if (size >= 0 and remaining <= 0) or len(data) < self._max_part_bytes:
                    break
            if remaining > 0:
                raise TechnicalError(
                    f"Premature EOF uploading {file_name}: read "
                    f"{size - remaining} of {size} bytes"
                )
            if size < 0:
                logger.info(
                    "Discord store %s reached EOF for %s: %d attachments, "
                    "%d awaiting confirmation",
                    self.key,
                    file_name,
                    index,
                    sum(not task.done() for task in tasks),
                )
            started = time.monotonic()
            sent = list(await asyncio.gather(*tasks))
            if size < 0:
                logger.info(
                    "Discord store %s confirmed all attachments for %s in %.1fs "
                    "after EOF",
                    self.key,
                    file_name,
                    time.monotonic() - started,
                )
            return sent
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for _ in range(unstarted[0]):
                self._upload_slots.release(background)
            # The error raised from here runs through this frame, and a task
            # in ``tasks`` holds it (or a sibling's): drop them, or the cycle
            # keeps every buffered part alive until a full collection.
            tasks.clear()
            raise
        finally:
            await file_msg.close()

    @property
    def read_slots(self) -> int:
        return self._max_concurrent_downloads

    @asynccontextmanager
    async def _download_slot(self) -> AsyncIterator[None]:
        with bandwidth.awaiting_download_slot():
            await self._download_slots.acquire()
        try:
            yield
        finally:
            self._download_slots.release()

    async def download_file(
        self, message_id: int, begin: int, end: int
    ) -> DownloadFileResp:
        async with self._download_slot():
            chunks, size = await self._retry(
                f"download of message {message_id}",
                lambda: self.next_bot.download(self.channel_id, message_id, begin, end),
            )

        async def guarded() -> AsyncIterator[bytes]:
            try:
                async with self._download_slot():
                    async for chunk in chunks:
                        yield chunk
            finally:
                await aclose_content(chunks)

        return DownloadFileResp(chunks=guarded(), size=size)

    @bandwidth.unmetered
    async def replace_document(self, message_id: int, buffer: bytes, name: str) -> int:
        if len(buffer) > self._max_part_bytes:
            raise TechnicalError(
                f"A {len(buffer)}-byte document does not fit one Discord message "
                f"({self._max_part_bytes} bytes)"
            )
        mid = await self._edit(
            f"replace_document {message_id}",
            message_id,
            lambda bot: bot.edit_file(self.channel_id, message_id, buffer, name),
        )
        cache = channel_cache(self.channel_id).id
        if (cached := cache.get(mid)) is not None and cached.document is not None:
            cache[mid] = MessageResp(
                message_id=mid,
                text=cached.text,
                document=type(cached.document)(
                    size=len(buffer),
                    id=cached.document.id,
                    access_hash=0,
                    file_reference=b"",
                    mime_type=cached.document.mime_type,
                ),
            )
        return mid

    # -- copies ------------------------------------------------------------

    async def copy_within(self, message_ids: List[int]) -> List[int]:
        """Copy by streaming down and up again; Discord has no server-side copy."""
        res: List[int] = []
        for mid in message_ids:
            message = (await self.get_messages([mid]))[0]
            if not message or not message.document:
                raise MessageNotFound(message_id=mid)
            size = message.document.size
            resp = await self.download_file(mid, 0, size - 1)
            sent = await self.upload(
                FileMessageFromStream.new(
                    stream=resp.chunks, size=size, name=f"part-{mid}"
                )
            )
            if len(sent) != 1:
                raise TechnicalError(
                    f"Re-uploading message {mid} produced {len(sent)} parts"
                )
            res.append(sent[0].message_id)
        return res

    async def copy_from(
        self, source: IStore, message_ids: List[int]
    ) -> Optional[List[int]]:
        # Forwarding exists, but a forward is an immutable snapshot that
        # refers to the original attachment; it is not an independent
        # copy. Callers re-upload instead.
        return None

    # -- bookkeeping -------------------------------------------------------

    @property
    def deletes_on_remove(self) -> bool:
        return self._delete_on_remove

    async def delete_messages(
        self, message_ids: Iterable[int], force: bool = False
    ) -> None:
        if not force and not self.deletes_on_remove:
            return
        unique = list({mid for mid in message_ids if mid > 0})
        if not unique:
            return
        cache = channel_cache(self.channel_id).id
        try:
            await self._retry(
                "delete_messages",
                lambda: self.next_bot.delete_messages(self.channel_id, unique),
            )
        except Exception as ex:
            logger.warning(
                f"Failed to delete Discord messages {unique} in store {self.key}: {ex}"
            )
        for mid in unique:
            if mid in cache:
                cache[mid] = None

    async def pin_message(self, message_id: int) -> None:
        await self._retry(
            f"pin_message {message_id}",
            lambda: self.next_bot.pin_message(self.channel_id, message_id),
        )

    async def get_pinned_message(self) -> MessageRespWithDocument:
        from vulquantafs.errors import NoPinnedMessage

        pins = await self._retry(
            "get_pinned_messages",
            lambda: self.next_bot.get_pinned_messages(self.channel_id),
        )
        for message in pins:
            if message.document is not None and message.text not in _OVERFLOW_CAPTIONS:
                return MessageRespWithDocument(
                    message_id=message.message_id,
                    text=message.text,
                    document=message.document,
                )
        raise NoPinnedMessage()

    async def close(self) -> None:
        for bot in self._bots:
            await bot.close()
