import asyncio
import logging
import os
from typing import List, Optional, Sequence, TypeVar

from pyrogram import Client, file_id
from pyrogram import enums as e
from pyrogram import types as t
from pyrogram.errors import MessageIdInvalid, MessageIdsEmpty, MessageNotModified
from pyrogram.raw import functions as rf
from pyrogram.raw import types as rt

from vulquantafs import bandwidth, faults, netproxy
from vulquantafs.backends.telegram.interface import ITDLibClient, channel_number
from vulquantafs.config import Config
from vulquantafs.errors import (
    MessageNotFound,
    RpcTimeoutError,
    TechnicalError,
    UnDownloadableMessage,
)
from vulquantafs.reqres import (
    DeleteMessagesReq,
    Document,
    DownloadFileReq,
    DownloadFileResp,
    EditMessageMediaReq,
    EditMessageTextReq,
    ForwardMessagesReq,
    GetMeResp,
    GetMessagesReq,
    GetMessagesResp,
    GetMessagesRespNoNone,
    GetPinnedMessageReq,
    Message,
    MessageResp,
    PinMessageReq,
    SaveBigFilePartReq,
    SaveFilePartReq,
    SaveFilePartResp,
    SearchMessageReq,
    SendFileReq,
    SendMessageResp,
    SendTextReq,
)
from vulquantafs.utils.chunk_cache import chunk_cache
from vulquantafs.utils.files import write_private
from vulquantafs.utils.message_cache import channel_cache
from vulquantafs.utils.others import exclude_none

logger = logging.getLogger(__name__)

# ``Client.get_file`` counts its offset in chunks of this size, not in
# bytes, and always starts on a chunk boundary.
GET_FILE_CHUNK_SIZE = 1024 * 1024


T = TypeVar("T")


def assert_update[T](updates: rt.Updates, type_: type[T]) -> T:
    if len(updates.updates) > 0 and isinstance(updates.updates[0], type_):
        return updates.updates[0]
    raise TechnicalError(
        f"Expected update of type {type_.__name__}, got {type(updates.updates[0]).__name__ if updates.updates else 'None'}"
    )


class PyrogramAPI(ITDLibClient):
    async def close(self) -> None:
        await self._client.stop()

    def __init__(self, client: Client):
        super().__init__()
        self._client = client

    @staticmethod
    def _transform_messages(
        messages: Sequence[Optional[t.Message]],
    ) -> GetMessagesResp:
        res = GetMessagesResp()

        for m in messages:
            # Pyrogram answers a deleted message with an empty one.
            if not m or m.empty is True:
                res.append(None)
                continue

            message_resp = MessageResp(
                message_id=m.id,
                text="",
                document=None,
            )

            if m.text:
                message_resp.text = m.text

            if doc := m.document:
                file_id_obj = file_id.FileId.decode(m.document.file_id)
                message_resp.document = Document(
                    size=doc.file_size,
                    id=file_id_obj.media_id,
                    access_hash=file_id_obj.access_hash,
                    file_reference=file_id_obj.file_reference,
                    mime_type=doc.mime_type,
                )
            res.append(message_resp)
        return res

    async def get_messages(self, req: GetMessagesReq) -> GetMessagesResp:
        cache = channel_cache(req.chat).id
        # Answered from here and not from the cache, which holds a limited
        # number of messages: of a longer list it would have lost the first.
        found = dict(zip(req.message_ids, cache.gets(req.message_ids)))
        if message_id_to_fetch := cache.find_nonexistent(req.message_ids):
            if not (
                fetched_messages := await self._bounded(
                    "get_messages",
                    self._client.get_messages(
                        chat_id=req.chat, message_ids=message_id_to_fetch
                    ),
                )
            ):
                raise TechnicalError(
                    f"Failed to fetch messages with ids {message_id_to_fetch} from chat {req.chat}"
                )

            if isinstance(fetched_messages, t.Message):
                fetched_messages = [fetched_messages]

            for message in exclude_none(self._transform_messages(fetched_messages)):
                cache[message.message_id] = found[message.message_id] = message

        return GetMessagesResp(found[mid] for mid in req.message_ids)

    async def send_text(self, req: SendTextReq) -> SendMessageResp:
        message = await self._bounded(
            "send_text",
            self._client.send_message(chat_id=req.chat, text=req.text),
        )
        return SendMessageResp(message_id=message.id)

    @staticmethod
    def _forget(chat: int, message_id: int) -> None:
        channel_cache(chat).id[message_id] = None
        chunk_cache().invalidate(chat, message_id)

    async def edit_message_text(self, req: EditMessageTextReq) -> SendMessageResp:
        self._forget(req.chat, req.message_id)
        try:
            message = await self._bounded(
                "edit_message_text",
                self._client.edit_message_text(
                    chat_id=req.chat,
                    message_id=req.message_id,
                    text=req.text,
                ),
            )
        except MessageNotModified:
            return SendMessageResp(message_id=req.message_id)
        except MessageIdInvalid as ex:
            raise MessageNotFound(message_id=req.message_id) from ex
        finally:
            # Again: a read during the edit may have kept the old content.
            self._forget(req.chat, req.message_id)
        return SendMessageResp(message_id=message.id)

    async def edit_message_media(self, req: EditMessageMediaReq) -> Message:
        file = (
            rt.InputFileBig(  # type: ignore
                id=req.file.id, parts=req.file.parts, name=req.file.name
            )
            if req.file.big
            else rt.InputFile(  # type: ignore
                id=req.file.id,
                parts=req.file.parts,
                name=req.file.name,
                md5_checksum="",
            )
        )
        self._forget(req.chat, req.message_id)
        try:
            updates: rt.Updates = await self._bounded(
                "edit_message_media",
                self._client.invoke(
                    rf.messages.EditMessage(
                        peer=await self._client.resolve_peer(req.chat),  # type: ignore
                        id=req.message_id,
                        media=rt.InputMediaUploadedDocument(  # type: ignore
                            file=file,
                            mime_type="application/octet-stream",
                            attributes=[],
                        ),
                    )
                ),
            )

            update = assert_update(updates, rt.UpdateEditChannelMessage)
            message: t.Message = update.message  # type: ignore
        finally:
            # Again: a read during the edit may have kept the old content.
            self._forget(req.chat, req.message_id)
        return Message(message_id=message.id)

    async def search_messages(self, req: SearchMessageReq) -> GetMessagesRespNoNone:
        cache = channel_cache(req.chat).search
        if req.search not in cache:
            if messages := self._client.search_messages(
                chat_id=req.chat, query=req.search
            ):
                res: List[t.Message] = []
                while True:
                    try:
                        message = await self._bounded(
                            "search_messages", messages.__anext__()
                        )
                    except StopAsyncIteration:
                        break
                    if not message:
                        continue
                    res.append(message)
                cache[req.search] = tuple(exclude_none(self._transform_messages(res)))
        return GetMessagesRespNoNone(cache[req.search])

    async def get_latest_pinned_message(
        self, req: GetPinnedMessageReq
    ) -> Optional[MessageResp]:
        channel = await self._bounded(
            "resolve_peer", self._client.resolve_peer(req.chat)
        )
        try:
            answer = await self._bounded(
                "get_messages",
                self._client.invoke(
                    rf.channels.GetMessages(
                        channel=channel, id=[rt.InputMessagePinned()]
                    )
                ),
            )
            message_id = next(
                (m.id for m in answer.messages if not isinstance(m, rt.MessageEmpty)),
                None,
            )
        except MessageIdsEmpty:
            message_id = None

        if message_id is None:
            full = await self._bounded(
                "get_full_channel",
                self._client.invoke(rf.channels.GetFullChannel(channel=channel)),
            )
            if not (message_id := full.full_chat.pinned_msg_id):
                return None

        # Not through ``get_messages``, whose cache may be out of date.
        message = await self._bounded(
            "get_messages",
            self._client.get_messages(chat_id=req.chat, message_ids=message_id),
        )
        if not message or message.empty:
            raise TechnicalError(f"Pinned message {message_id} could not be read")
        return self._transform_messages([message])[0]

    async def get_pinned_messages(
        self, req: GetPinnedMessageReq
    ) -> GetMessagesRespNoNone:
        if pinned_messages := self._client.search_messages(
            chat_id=req.chat, filter=e.MessagesFilter.PINNED
        ):
            while True:
                try:
                    message = await self._bounded(
                        "get_pinned_messages", pinned_messages.__anext__()
                    )
                except StopAsyncIteration:
                    break
                return GetMessagesRespNoNone(
                    list(exclude_none(self._transform_messages([message])))
                )
        return []

    async def pin_message(self, req: PinMessageReq) -> None:
        await self._bounded(
            "pin_message",
            self._client.pin_chat_message(
                chat_id=req.chat,
                message_id=req.message_id,
                disable_notification=True,
            ),
        )

    async def save_big_file_part(self, req: SaveBigFilePartReq) -> SaveFilePartResp:
        success = await self._bounded(
            "save_big_file_part",
            self._client.invoke(
                rf.upload.SaveBigFilePart(
                    file_id=req.file_id,
                    file_part=req.file_part,
                    bytes=req.bytes,
                    file_total_parts=req.file_total_parts,
                )
            ),
        )
        return SaveFilePartResp(success=success)

    async def save_file_part(self, req: SaveFilePartReq) -> SaveFilePartResp:
        success = await self._bounded(
            "save_file_part",
            self._client.invoke(
                rf.upload.SaveFilePart(
                    file_id=req.file_id,
                    file_part=req.file_part,
                    bytes=req.bytes,
                )
            ),
        )
        return SaveFilePartResp(success=success)

    async def send_big_file(self, req: SendFileReq) -> SendMessageResp:
        updates: rt.Updates = await self._bounded(
            "send_big_file",
            self._client.invoke(
                rf.messages.SendMedia(
                    peer=await self._client.resolve_peer(req.chat),  # type: ignore
                    media=rt.InputMediaUploadedDocument(  # type: ignore
                        file=rt.InputFileBig(  # type: ignore
                            id=req.file.id,
                            parts=req.file.parts,
                            name=req.file.name,
                        ),
                        mime_type="application/octet-stream",
                        attributes=[rt.DocumentAttributeFilename(file_name=req.file.name)],  # type: ignore
                    ),
                    message=req.caption,
                    random_id=req.file.id,
                )
            ),
        )
        update = assert_update(updates, rt.UpdateMessageID)
        return SendMessageResp(message_id=update.id)

    async def send_small_file(self, req: SendFileReq) -> SendMessageResp:
        updates: rt.Updates = await self._bounded(
            "send_small_file",
            self._client.invoke(
                rf.messages.SendMedia(
                    peer=await self._client.resolve_peer(req.chat),  # type: ignore
                    media=rt.InputMediaUploadedDocument(  # type: ignore
                        file=rt.InputFile(  # type: ignore
                            id=req.file.id,
                            parts=req.file.parts,
                            name=req.file.name,
                            md5_checksum="",
                        ),
                        mime_type="application/octet-stream",
                        attributes=[
                            rt.DocumentAttributeFilename(file_name=req.file.name)
                        ],  # type: ignore
                    ),
                    message=req.caption,
                    random_id=req.file.id,
                )
            ),
        )
        update = assert_update(updates, rt.UpdateMessageID)
        return SendMessageResp(message_id=update.id)

    async def forward_messages(self, req: ForwardMessagesReq) -> list[SendMessageResp]:
        # Awaited directly, without a deadline: a forward that Telegram
        # carries out after a timeout would leave copies nobody knows of.
        # A simulated outage refuses it before anything is sent.
        await faults.gate("telegram", "forward_messages", RpcTimeoutError)
        forwarded = await self._client.forward_messages(
            chat_id=req.to_chat,
            from_chat_id=req.from_chat,
            message_ids=list(req.message_ids),
        )
        if isinstance(forwarded, t.Message):
            forwarded = [forwarded]
        if not forwarded or len(forwarded) != len(req.message_ids):
            raise TechnicalError(
                f"Forwarding {len(req.message_ids)} messages from {req.from_chat} "
                f"to {req.to_chat} returned "
                f"{len(forwarded) if forwarded else 0} messages"
            )
        return [SendMessageResp(message_id=m.id) for m in forwarded]

    async def download_file(self, req: DownloadFileReq) -> DownloadFileResp:
        if not (
            message := await self._bounded(
                f"download of message {req.message_id}",
                self._client.get_messages(chat_id=req.chat, message_ids=req.message_id),
            )
        ) or not isinstance(message, t.Message):
            raise TechnicalError(
                f"Message with id {req.message_id} not found in chat {req.chat}"
            )

        if not message.document:
            raise UnDownloadableMessage(message.id)

        bytes_to_read = req.end - req.begin + 1

        async def chunks():
            rest = bytes_to_read

            if req.end < req.begin:
                raise TechnicalError(
                    f"Invalid range: end must be greater than or equal to begin, got begin={req.begin} end={req.end}"
                )

            # The bytes between the chunk boundary and the wanted offset
            # arrive first and are dropped.
            skip = req.begin % GET_FILE_CHUNK_SIZE
            if res := self._client.get_file(
                file_id=file_id.FileId.decode(message.document.file_id),
                offset=req.begin // GET_FILE_CHUNK_SIZE,
            ):
                while True:
                    try:
                        chunk = await self._bounded(
                            f"download of message {req.message_id}",
                            res.__anext__(),
                        )
                    except StopAsyncIteration:
                        break
                    await bandwidth.DOWNLOAD.take(len(chunk))
                    if skip:
                        if len(chunk) <= skip:
                            skip -= len(chunk)
                            continue
                        chunk = chunk[skip:]
                        skip = 0
                    if len(chunk) > rest:
                        chunk = chunk[:rest]
                    yield chunk
                    rest -= len(chunk)
                    if rest <= 0:
                        break

            if rest > 0:
                # A stream that stops early would otherwise be passed on as
                # a complete one, and the caller has already promised the
                # full range to its client.
                raise TechnicalError(
                    f"Download of message {req.message_id} ended after "
                    f"{bytes_to_read - rest} of {bytes_to_read} bytes "
                    f"(range {req.begin}-{req.end})"
                )

        return DownloadFileResp(chunks=chunks(), size=bytes_to_read)

    async def delete_messages(self, req: DeleteMessagesReq) -> None:
        if not req.message_ids:
            return
        cache = channel_cache(req.chat).id
        for mid in req.message_ids:
            cache[mid] = None
            chunk_cache().invalidate(req.chat, mid)

        async def delete() -> None:
            # No deadline: VulquantaFS does not retry a failed delete, so an
            # abandoned one would leave that data in Telegram for good.
            await self._client.delete_messages(
                chat_id=req.chat, message_ids=list(req.message_ids)
            )

        # Simulated like every call; a refused deletion is kept and carried
        # out once Telegram is operational again.
        await faults.gate_deletion(
            "telegram",
            f"delete_messages of {len(req.message_ids)} message(s)",
            delete,
            RpcTimeoutError,
        )
        await delete()

    async def resolve_channel_id(self, channel_id: str) -> int:
        number = channel_number(channel_id)
        if number is None:
            name = channel_id.strip().lstrip("@")
            channel = await self._client.resolve_peer(f"@{name}")
            if not isinstance(channel, rt.InputPeerChannel):
                raise TechnicalError(f"Invalid channel id {channel_id}")
            number = channel.channel_id
        # Pyrogram takes a number without this for a user.
        return int(f"-100{number}")

    async def _get_me(self) -> GetMeResp:
        me = await self._client.get_me()
        return GetMeResp(
            name=(
                f"@{me.username}"
                if me.username
                else f"{me.first_name} {me.last_name or ''}".strip()
            ),
            is_premium=bool(me.is_premium),
        )


class Session:
    def __init__(self, session_file: str):
        self.session_file = session_file

    def get(self) -> Optional[str]:
        if os.path.exists(self.session_file):
            with open(self.session_file, "r") as f:
                return f.read().strip()
        return None

    def save_multibot(self, session_string: str):
        dir_ = os.path.dirname(self.session_file)
        if os.path.isfile(dir_):
            raise Exception(
                f"{dir_} is a session file which only supports one bot session. "
                f"Please remove the file to upgrade to multi-bot version."
            )
        self.save(session_string)

    def save(self, session_string: str):
        # Whoever can read this file is logged in as the account or bot.
        write_private(self.session_file, session_string.encode())


def _proxy() -> dict | None:
    """The Telegram proxy in Pyrogram's format, or ``None`` for direct."""
    spec = netproxy.proxy_for("telegram")
    return netproxy.pyrogram_proxy(spec) if spec else None


async def login_as_account(config: Config) -> Client:
    if not config.telegram.account:
        raise TechnicalError("Account configuration is missing")

    api_id = config.telegram.api_id
    api_hash = config.telegram.api_hash

    session = Session(config.telegram.account.session_file)
    if sess := session.get():
        client = Client(
            proxy=_proxy(),
            name="account",
            session_string=sess,
            api_id=api_id,
            api_hash=api_hash,
        )
        await client.start()
    else:
        client = Client(
            proxy=_proxy(),
            name="account",
            api_id=api_id,
            api_hash=api_hash,
            in_memory=True,
        )
        await client.start()
        session.save(await client.export_session_string())

    if (me := await client.get_me()) and isinstance(me, t.User) and me.username:
        logger.info(f"logged in as @{me.username}")
    else:
        logger.warning("logged in as account, but no username found")

    return client


async def login_as_bots(config: Config) -> List[Client]:
    api_id = config.telegram.api_id
    api_hash = config.telegram.api_hash

    bot_tokens = config.telegram.bot.tokens or [config.telegram.bot.token]

    async def login(token: str) -> Client:
        bot_id, _ = token.split(":")

        session = Session(
            os.path.join(config.telegram.bot.session_file, f"{bot_id}.session")
        )

        if sess := session.get():
            client = Client(
                proxy=_proxy(),
                name=bot_id,
                session_string=sess,
                api_id=api_id,
                api_hash=api_hash,
            )
            await client.start()
        else:
            client = Client(
                proxy=_proxy(),
                name="vulquantafs",
                bot_token=token,
                api_id=api_id,
                api_hash=api_hash,
                in_memory=True,
            )
            await client.start()
            session.save_multibot(await client.export_session_string())

        if (me := await client.get_me()) and isinstance(me, t.User) and me.username:
            logger.info(f"logged in as @{me.username}")
        else:
            logger.warning("logged in as bot, but no username found")

        return client

    return await asyncio.gather(*(login(token) for token in bot_tokens))
