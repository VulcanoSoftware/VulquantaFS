"""Thin wrapper around discord.py for one bot.

Everything the store needs from Discord is here, in plain methods;
the store layers rate limiting, retries, partitioning and overflow on
top. Adapted from the dcfs project (Apache 2.0, see NOTICE).

Facts this module relies on (checked September 2026):

* Attachment URLs are signed and expire (the ``ex`` parameter, about a
  day). Fetching the message again yields fresh URLs, so a download
  always starts from a freshly fetched message and never from a stored
  URL.
* Bulk deletion takes at most 100 ids and refuses messages older than
  14 days; those are deleted one by one.
* ``channel.pins()`` is a paginated async iterator since discord.py 2.6.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
)

import aiohttp
import discord
from discord.utils import snowflake_time

from vulquantafs import bandwidth, faults, netproxy
from vulquantafs.errors import MessageNotFound, TechnicalError
from vulquantafs.reqres import Document, MessageResp

logger = logging.getLogger(__name__)

# Messages older than this cannot be bulk deleted.
BULK_DELETE_MAX_AGE = timedelta(days=14)
BULK_DELETE_BATCH_SIZE = 100

# Bytes per chunk handed to the consumer of a download.
DOWNLOAD_CHUNK_SIZE = 1024 * 1024

# A download that stalls this long is abandoned rather than hanging a
# WebDAV request forever.
DOWNLOAD_CONNECT_TIMEOUT = 15.0
DOWNLOAD_READ_TIMEOUT = 120.0
# An upload that an upload limit slows down.
ATTACHMENT_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=30.0)


@dataclass
class SentMessage:
    message_id: int
    document: Optional[Document] = None


def _to_message_resp(message: discord.Message) -> MessageResp:
    doc = None
    if message.attachments:
        att = message.attachments[0]
        # Only ``size`` and ``mime_type`` matter above this layer; the
        # Telegram-specific fields are filled with placeholders.
        doc = Document(
            size=att.size,
            id=att.id,
            access_hash=0,
            file_reference=b"",
            mime_type=att.content_type,
        )
    return MessageResp(message_id=message.id, text=message.content or "", document=doc)


# What a simulated outage raises for a REST or CDN request: the same class a
# real refused connection is (aiohttp's ClientConnectorError derives from it).
# It is a ClientConnectionError for the handlers that catch those, and an
# OSError, so ``is_transient`` retries it within the configured budget like
# a real outage -- a bare ClientConnectionError is neither and skipped it.
SIMULATED_OUTAGE_ERROR = aiohttp.ClientOSError


# Pause before a broken gateway session is opened again, doubling per failure.
GATEWAY_RETRY_BASE_S = 5.0
GATEWAY_RETRY_MAX_S = 300.0


def is_transient(ex: Exception) -> bool:
    """Whether a retry of the failed request is likely to succeed.

    Rate limits, server errors, timeouts and connection failures are
    transient; other client errors (permissions, bad requests) are not.
    """
    if getattr(ex, "deletion_kept", False):
        # A deletion a simulated outage refused is kept and carried out later;
        # retrying it now would only keep it a second time.
        return False
    if isinstance(ex, discord.RateLimited):
        return True
    status: Any = getattr(ex, "status", None)
    if status is not None:
        if status == 429 or 500 <= status < 600:
            return True
        if 400 <= status < 500:
            return False
    return isinstance(
        ex,
        (
            asyncio.TimeoutError,
            ConnectionError,
            IOError,
            # A connection that broke halfway is no OSError in aiohttp
            # ("Server disconnected"): left out, one dropped connection threw
            # away a replication that had been running for over an hour.
            aiohttp.ClientConnectionError,
            aiohttp.ClientPayloadError,
            EOFError,
            *netproxy.client_errors(),
        ),
    )


def _release(buffer: io.BytesIO) -> None:
    """Free the bytes of an attachment as soon as its request is over.

    discord.py replaces ``close`` of the buffer during the request and
    aiohttp closes the buffer afterwards through the event loop's thread
    pool. While that pool is busy those closes queue up, and each queued
    close pins its part (about 9.5 MiB, twice: aiohttp copies the buffer).
    Closing here, with the real method, does not wait for anyone.
    """
    io.BytesIO.close(buffer)


class DiscordBotAPI:
    """One logged-in bot, addressing channels by id."""

    def __init__(self, bot: discord.Client, name: str = "discord-bot"):
        self._bot = bot
        self.name = name
        self._http: Optional[aiohttp.ClientSession] = None

    # -- plumbing ----------------------------------------------------------

    async def _session(self) -> aiohttp.ClientSession:
        await faults.gate("discord", "CDN request", SIMULATED_OUTAGE_ERROR)
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(
                **netproxy.aiohttp_session_kwargs("discord")
            )
        return self._http

    async def _channel(self, channel_id: int) -> Any:
        channel = self._bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self._bot.fetch_channel(channel_id)
            except discord.NotFound:
                raise TechnicalError(f"Discord channel {channel_id} not found")
            except discord.Forbidden:
                raise TechnicalError(
                    f"The bot may not access Discord channel {channel_id}"
                )
        return channel

    async def _fetch(self, channel_id: int, message_id: int) -> discord.Message:
        channel = await self._channel(channel_id)
        try:
            return await channel.fetch_message(message_id)
        except discord.NotFound:
            raise MessageNotFound(message_id=message_id)

    async def close(self) -> None:
        if self._http and not self._http.closed:
            await self._http.close()
        await self._bot.close()

    # -- messages ----------------------------------------------------------

    async def send_text(self, channel_id: int, text: str) -> SentMessage:
        channel = await self._channel(channel_id)
        message = await channel.send(text)
        return SentMessage(message_id=message.id)

    async def send_file(
        self, channel_id: int, data: bytes, name: str, caption: str = ""
    ) -> SentMessage:
        channel = await self._channel(channel_id)
        buffer = bandwidth.MeteredBytes(data)
        try:
            message = await channel.send(
                content=caption or None, file=discord.File(buffer, filename=name)
            )
        finally:
            _release(buffer)
        return SentMessage(
            message_id=message.id, document=_to_message_resp(message).document
        )

    async def get_author_id(self, channel_id: int, message_id: int) -> int:
        """The user id of whoever sent the message.

        Discord lets a bot edit its own messages only; the store uses
        this to hand an edit to the bot that sent the message.
        """
        return (await self._fetch(channel_id, message_id)).author.id

    async def edit_text(self, channel_id: int, message_id: int, text: str) -> int:
        message = await self._fetch(channel_id, message_id)
        # A text-only message; drop any attachment an overflow left behind.
        await message.edit(content=text, attachments=[])
        return message.id

    async def edit_file(
        self,
        channel_id: int,
        message_id: int,
        data: bytes,
        name: str,
        caption: Optional[str] = None,
    ) -> int:
        message = await self._fetch(channel_id, message_id)
        buffer = bandwidth.MeteredBytes(data)
        try:
            await message.edit(
                content=caption,
                attachments=[discord.File(buffer, filename=name)],
            )
        finally:
            _release(buffer)
        return message.id

    async def get_message(
        self, channel_id: int, message_id: int
    ) -> Optional[MessageResp]:
        try:
            return _to_message_resp(await self._fetch(channel_id, message_id))
        except MessageNotFound:
            return None

    async def get_messages(
        self, channel_id: int, message_ids: Sequence[int]
    ) -> List[Optional[MessageResp]]:
        # Discord has no bulk fetch; requests run concurrently and the
        # library's rate limiter paces them.
        return list(
            await asyncio.gather(
                *(self.get_message(channel_id, mid) for mid in message_ids)
            )
        )

    async def get_pinned_messages(self, channel_id: int) -> List[MessageResp]:
        channel = await self._channel(channel_id)
        pins: List[MessageResp] = []
        async for message in channel.pins():
            pins.append(_to_message_resp(message))
        return pins

    async def pin_message(self, channel_id: int, message_id: int) -> None:
        message = await self._fetch(channel_id, message_id)
        await message.pin()

    async def delete_messages(
        self, channel_id: int, message_ids: Sequence[int]
    ) -> None:
        """Delete messages, in bulk where Discord allows it.

        Bulk deletion is refused for messages older than 14 days; their
        age is known from the snowflake, so they are deleted one by one
        without a failing request first.

        A simulated outage applies to every request (one bulk batch or one
        single message) like to any other call. When it refuses one, that
        request and every later one are kept and carried out once Discord is
        operational again, each on its own, so a replay keeps its progress.
        """
        await self._delete_units(channel_id, _deletion_units(list(message_ids)))

    async def _delete_units(self, channel_id: int, units: List[List[int]]) -> None:
        queue = list(units)
        while queue:
            unit = queue.pop(0)
            try:
                await faults.gate_deletion(
                    "discord",
                    _what(unit),
                    self._replay(channel_id, unit),
                    aiohttp.ClientConnectionError,
                )
            except aiohttp.ClientConnectionError:
                for later in queue:
                    faults.keep(
                        "discord", _what(later), self._replay(channel_id, later)
                    )
                raise
            # A bulk request that cannot be used (anymore) is split into
            # single-message requests, each meeting the outage on its own.
            try:
                follow = await self._run_unit(channel_id, unit)
            except aiohttp.ClientConnectionError as ex:
                if getattr(ex, "deletion_kept", False):
                    for later in queue:
                        faults.keep(
                            "discord", _what(later), self._replay(channel_id, later)
                        )
                raise
            queue[0:0] = follow

    def _replay(
        self, channel_id: int, unit: List[int]
    ) -> Callable[[], Awaitable[List[Tuple[str, Callable[[], Awaitable[Any]]]]]]:
        """The kept form of one request: the request itself (the outage was
        applied to it already). Follow-up requests it turns into go back to
        the replay queue as entries of their own, so their progress is kept."""

        async def replay() -> List[Tuple[str, Callable[[], Awaitable[Any]]]]:
            follow = await self._run_unit(channel_id, unit)
            return [(_what(u), self._replay(channel_id, u)) for u in follow]

        return replay

    async def _run_unit(self, channel_id: int, unit: List[int]) -> List[List[int]]:
        token = _DELETING.set(True)
        try:
            return await self._delete(channel_id, unit)
        finally:
            _DELETING.reset(token)

    async def _delete(self, channel_id: int, unit: Sequence[int]) -> List[List[int]]:
        """One request: a bulk deletion of ``unit``, or one message.

        Returns the single-message requests that replace a bulk request
        Discord would refuse: messages that are by now too old for bulk
        deletion (checked when the request runs, also for a kept one), or a
        batch of which some messages are gone already.
        """
        channel = await self._channel(channel_id)
        # The lookup may have waited on Discord: an outage declared meanwhile
        # still stops (and keeps) this request.
        faults.recheck_deletion(
            "discord",
            _what(list(unit)),
            self._replay(channel_id, list(unit)),
            aiohttp.ClientConnectionError,
        )
        if len(unit) == 1:
            await self._delete_one(channel, unit[0])
            return []
        cutoff = datetime.now(timezone.utc) - BULK_DELETE_MAX_AGE + timedelta(minutes=5)
        if any(snowflake_time(mid) <= cutoff for mid in unit):
            return [[mid] for mid in unit]
        try:
            await channel.delete_messages([discord.Object(id=mid) for mid in unit])
        except discord.NotFound:
            # Some of them are gone already; the rest still have to go.
            return [[mid] for mid in unit]
        return []

    @staticmethod
    async def _delete_one(channel: Any, message_id: int) -> None:
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.NotFound:
            logger.debug(f"Discord message {message_id} is gone already")

    # -- downloads ---------------------------------------------------------

    async def download(
        self, channel_id: int, message_id: int, begin: int, end: int
    ) -> tuple[AsyncIterator[bytes], int]:
        """Stream ``[begin, end]`` (inclusive; ``end == -1`` is the end) of
        the first attachment. Returns the chunk iterator and the size of
        the range.

        The message is fetched first so the signed CDN URL is fresh; a
        CDN that ignores the ``Range`` header (answers 200) is sliced in
        memory so the contract holds either way.
        """
        message = await self._fetch(channel_id, message_id)
        if not message.attachments:
            raise TechnicalError(f"Discord message {message_id} has no attachment")
        attachment = message.attachments[0]
        if end < 0 or end >= attachment.size:
            end = attachment.size - 1
        if begin > end:
            raise TechnicalError(
                f"Invalid range {begin}-{end} for Discord message {message_id}"
            )
        size = end - begin + 1

        headers: Dict[str, str] = {}
        wants_range = begin > 0 or end < attachment.size - 1
        if wants_range:
            headers["Range"] = f"bytes={begin}-{end}"

        session = await self._session()
        timeout = aiohttp.ClientTimeout(
            sock_connect=DOWNLOAD_CONNECT_TIMEOUT, sock_read=DOWNLOAD_READ_TIMEOUT
        )
        # An https proxy is given per request (the session carries only the
        # connector-based kinds), so attachment downloads use it too.
        response = await session.get(
            attachment.url,
            headers=headers,
            timeout=timeout,
            proxy=netproxy.aiohttp_request_proxy("discord"),
        )
        if response.status >= 400:
            response.close()
            error = TechnicalError(
                f"Discord CDN answered {response.status} for message {message_id}"
            )
            # Lets ``is_transient`` tell a hiccup of the CDN from a refusal.
            setattr(error, "status", response.status)
            raise error
        range_honoured = not wants_range or response.status == 206

        async def chunks() -> AsyncIterator[bytes]:
            try:
                if range_honoured:
                    async for chunk in response.content.iter_chunked(
                        DOWNLOAD_CHUNK_SIZE
                    ):
                        await bandwidth.DOWNLOAD.take(len(chunk))
                        # An outage set mid-download interrupts it.
                        await faults.gate("discord", "download", SIMULATED_OUTAGE_ERROR)
                        yield chunk
                    return
                # The CDN sent the whole attachment: skip to the range.
                skipped = 0
                delivered = 0
                async for chunk in response.content.iter_chunked(DOWNLOAD_CHUNK_SIZE):
                    await bandwidth.DOWNLOAD.take(len(chunk))
                    if skipped < begin:
                        drop = min(len(chunk), begin - skipped)
                        skipped += drop
                        chunk = chunk[drop:]
                    if not chunk:
                        continue
                    take = min(len(chunk), size - delivered)
                    if take <= 0:
                        break
                    await faults.gate("discord", "download", SIMULATED_OUTAGE_ERROR)
                    yield chunk[:take]
                    delivered += take
                    if delivered >= size:
                        break
            finally:
                response.close()

        return chunks(), size

    # -- identity ----------------------------------------------------------

    @property
    def user_name(self) -> str:
        user = self._bot.user
        return user.name if user else self.name

    @property
    def user_id(self) -> Optional[int]:
        user = self._bot.user
        return user.id if user else None


# A login is retried on Discord-side failures (5xx from the API, a refused
# connection) since those clear within seconds; a rejected token is not.
LOGIN_MAX_ATTEMPTS = 5
LOGIN_RETRY_INTERVAL = 5.0


async def login_as_bot(
    token: str,
    max_attempts: int = LOGIN_MAX_ATTEMPTS,
    retry_interval: float = LOGIN_RETRY_INTERVAL,
) -> discord.Client:
    """Log a bot in and wait until its gateway session is ready.

    Transient failures (Discord answering 5xx, connection errors) are
    retried with backoff; anything else, notably an invalid token, is
    raised at once. A failed attempt closes its client so no session
    is left open.
    """
    last: Optional[Exception] = None
    try:
        for attempt in range(1, max_attempts + 1):
            bot = _new_bot()
            try:
                await bot.login(token)
                await _connect(bot)
                return bot
            except Exception as ex:
                await bot.close()
                if not is_transient(ex):
                    raise
                last = ex
                if attempt == max_attempts:
                    break
                delay = min(retry_interval * attempt, 60.0)
                logger.warning(
                    f"Discord login failed ({ex}); "
                    f"attempt {attempt}/{max_attempts}, retrying in {delay:.0f}s"
                )
                await asyncio.sleep(delay)
        raise TechnicalError(
            f"Discord login failed after {max_attempts} attempts: {last}"
        ) from last
    finally:
        # However this ends -- success, failure, or cancelled while waiting --
        # the kept error's traceback holds this frame: let go of it, or the
        # two keep each other (and what the frame holds) alive until a full
        # garbage collection.
        last = None


# Set while a deletion runs: the simulated outage was applied to the
# deletion as a whole (``gate_deletion``), not again to each of its requests.
_DELETING: ContextVar[bool] = ContextVar("vulquantafs_discord_deleting", default=False)


def _what(unit: List[int]) -> str:
    return f"deletion of {len(unit)} message(s)"


def _deletion_units(message_ids: List[int]) -> List[List[int]]:
    """Split a deletion into its requests: bulk batches of recent messages,
    then one request per message older than the bulk-deletion limit."""
    cutoff = datetime.now(timezone.utc) - BULK_DELETE_MAX_AGE + timedelta(minutes=5)
    recent = [mid for mid in message_ids if snowflake_time(mid) > cutoff]
    old = [mid for mid in message_ids if snowflake_time(mid) <= cutoff]
    units = [
        recent[start : start + BULK_DELETE_BATCH_SIZE]
        for start in range(0, len(recent), BULK_DELETE_BATCH_SIZE)
    ]
    return units + [[mid] for mid in old]


def _gate_requests(bot: discord.Client) -> None:
    """Apply a simulated Discord outage to every REST request of ``bot``.

    All of discord.py's API calls (sends, fetches, edits, pins, each
    deletion batch) pass through ``HTTPClient.request``, so each one meets
    the outage as a Discord that cannot be reached.
    """
    send = bot.http.request

    async def request(route: Any, **kwargs: Any) -> Any:
        method = str(getattr(route, "method", ""))
        path = str(getattr(route, "path", ""))
        if not _DELETING.get():
            await faults.gate(
                "discord", f"{method} {path}".strip(), SIMULATED_OUTAGE_ERROR
            )
        if bandwidth.metered() and kwargs.get("files"):
            # aiohttp ends a request after five minutes in total. At a low
            # limit a part of a file may take longer; the store has a
            # deadline of its own for those.
            kwargs.setdefault("timeout", ATTACHMENT_TIMEOUT)
        return await send(route, **kwargs)

    bot.http.request = request  # type: ignore[method-assign]


def _new_bot() -> discord.Client:
    intents = discord.Intents.default()
    intents.message_content = True
    intents.guilds = True

    # REST, the gateway and (below) CDN downloads share the service proxy;
    # without one this is the plain, unchanged client.
    bot = discord.Client(intents=intents, **netproxy.connector_kwargs("discord"))
    _gate_requests(bot)

    @bot.event
    async def on_ready():
        if bot.user is not None:
            logger.info(f"Discord: logged in as {bot.user} (id {bot.user.id})")

    return bot


async def _keep_connected(bot: discord.Client) -> None:
    """Run the gateway session, opening it again when it breaks for good.

    discord.py reconnects by itself, but only after the errors it knows. A
    proxy that refuses the connection for a moment raises one it does not,
    which ended the session of every bot until the next restart.
    """
    was_ready = False
    failures = 0
    while True:
        opened = time.monotonic()
        try:
            await bot.connect()
            return
        except Exception as ex:
            was_ready = was_ready or bot.is_ready()
            # Before the first session the login's own retries decide.
            if not was_ready or bot.is_closed() or not is_transient(ex):
                raise
            if time.monotonic() - opened > GATEWAY_RETRY_MAX_S:
                failures = 0
            # Capped: the power below would outgrow a float in a long outage.
            failures = min(failures + 1, 16)
            delay = min(GATEWAY_RETRY_BASE_S * 2 ** (failures - 1), GATEWAY_RETRY_MAX_S)
            logger.warning(
                "The Discord gateway session broke (%s: %s); opening it again "
                "in %.0fs",
                type(ex).__name__,
                ex,
                delay,
            )
        await asyncio.sleep(delay)


async def _connect(bot: discord.Client) -> None:
    """Open the gateway session in the background and wait until it is ready.

    ``wait_until_ready`` alone would hang forever if the connection
    fails, so the connect task is watched as well and its error raised.
    """
    connect = asyncio.get_running_loop().create_task(_keep_connected(bot))
    # The loop keeps only a weak reference to a task.
    setattr(bot, "_vulquantafs_session", connect)
    ready = asyncio.ensure_future(bot.wait_until_ready())
    done, _ = await asyncio.wait({connect, ready}, return_when=asyncio.FIRST_COMPLETED)
    if connect in done and not ready.done():
        ready.cancel()
        # connect() returns only when the session ends; raising here covers
        # both a failure and a session that closed before becoming ready.
        exc = connect.exception()
        if exc is not None:
            raise exc
        raise TechnicalError("Discord gateway session ended before it became ready")
