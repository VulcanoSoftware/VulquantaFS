"""Finding the pinned message as a bot, which may not search.

The real client libraries run here; only Telegram's answers are made up, by
a channel that refuses whatever a bot may not ask.
"""

import datetime
from typing import Any

import pytest
from pyrogram import Client
from pyrogram.errors import MessageIdsEmpty
from pyrogram.raw import functions as rf
from pyrogram.raw import types as rt
from telethon import TelegramClient
from telethon import functions as tlf
from telethon import types as tlt
from telethon.sessions import StringSession

from vulquantafs.backends.telegram.impl.pyrogram import PyrogramAPI
from vulquantafs.backends.telegram.impl.telethon import TelethonAPI
from vulquantafs.errors import TechnicalError
from vulquantafs.reqres import GetPinnedMessageReq
from vulquantafs.utils.message_cache import channel_cache

CHANNEL = 1234567890
NOW = datetime.datetime(2027, 1, 1, tzinfo=datetime.timezone.utc)


class Pins:
    """What is pinned, and which of the two questions find it."""

    def __init__(self, pinned=None, *, direct=True, full=True, readable=True):
        self.pinned = pinned
        self.direct = direct
        self.full = full
        self.readable = readable

    def message_id(self, asked_id):
        if asked_id is None:
            return self.pinned if self.direct else None
        return asked_id if self.readable else None


def telethon_api(pins: Pins) -> TelethonAPI:
    channel = tlt.Channel(
        id=CHANNEL, title="c", photo=tlt.ChatPhotoEmpty(), date=NOW, access_hash=7
    )

    class Bot(TelegramClient):
        def is_connected(self):
            return True

        async def __call__(self, request, *args, **kwargs):
            await request.resolve(self, _utils())
            bytes(request)  # what would be sent has to be valid
            if isinstance(request, tlf.channels.GetChannelsRequest):
                return tlt.messages.Chats([channel])
            if isinstance(request, tlf.channels.GetMessagesRequest):
                (what,) = request.id
                found = pins.message_id(getattr(what, "id", None))
                return tlt.messages.ChannelMessages(
                    pts=1,
                    count=1,
                    messages=[
                        (
                            _telethon_message(found)
                            if found
                            else tlt.MessageEmpty(getattr(what, "id", 0), None)
                        )
                    ],
                    topics=[],
                    chats=[channel],
                    users=[],
                )
            if isinstance(request, tlf.channels.GetFullChannelRequest):
                return tlt.messages.ChatFull(
                    full_chat=tlt.ChannelFull(
                        id=CHANNEL,
                        about="",
                        read_inbox_max_id=0,
                        read_outbox_max_id=0,
                        unread_count=0,
                        chat_photo=tlt.PhotoEmpty(id=0),
                        notify_settings=tlt.PeerNotifySettings(),
                        bot_info=[],
                        pts=1,
                        pinned_msg_id=pins.pinned if pins.full else None,
                    ),
                    chats=[channel],
                    users=[],
                )
            raise AssertionError(f"a bot may not send {type(request).__name__}")

    return TelethonAPI(Bot(StringSession(), 1, "hash"))


def _utils():
    from telethon import utils

    return utils


def _telethon_message(message_id):
    return tlt.Message(
        id=message_id,
        peer_id=tlt.PeerChannel(CHANNEL),
        date=NOW,
        message="",
        media=tlt.MessageMediaDocument(
            document=tlt.Document(
                id=99,
                access_hash=1,
                file_reference=b"r",
                date=NOW,
                mime_type="application/json",
                size=42,
                dc_id=2,
                attributes=[tlt.DocumentAttributeFilename("metadata.json")],
            )
        ),
    )


def pyrogram_api(pins: Pins) -> PyrogramAPI:
    client = Client("bot", api_id=1, api_hash="hash", in_memory=True)
    channel = rt.Channel(
        id=CHANNEL,
        title="c",
        photo=rt.ChatPhotoEmpty(),
        date=0,
        access_hash=7,
        usernames=[],
        restriction_reason=[],
    )

    async def resolve_peer(_chat):
        return rt.InputPeerChannel(channel_id=CHANNEL, access_hash=7)

    async def invoke(query, *args, **kwargs):
        query.write()  # what would be sent has to be valid
        if isinstance(query, rf.channels.GetMessages):
            (what,) = query.id
            asked = getattr(what, "id", None)
            found = pins.message_id(asked)
            if found is None and asked is None:
                raise MessageIdsEmpty()
            return rt.messages.ChannelMessages(
                pts=1,
                count=1,
                messages=[
                    (
                        _pyrogram_message(found)
                        if found
                        else rt.MessageEmpty(id=asked or 0)
                    )
                ],
                topics=[],
                chats=[channel],
                users=[],
            )
        if isinstance(query, rf.channels.GetFullChannel):
            return rt.messages.ChatFull(
                full_chat=rt.ChannelFull(
                    id=CHANNEL,
                    about="",
                    read_inbox_max_id=0,
                    read_outbox_max_id=0,
                    unread_count=0,
                    chat_photo=rt.PhotoEmpty(id=0),
                    notify_settings=rt.PeerNotifySettings(),
                    bot_info=[],
                    pts=1,
                    pinned_msg_id=pins.pinned if pins.full else None,
                ),
                chats=[channel],
                users=[],
            )
        raise AssertionError(f"a bot may not send {type(query).__name__}")

    fake: Any = client
    fake.resolve_peer = resolve_peer
    fake.invoke = invoke
    return PyrogramAPI(client)


def _pyrogram_message(message_id):
    return rt.Message(
        id=message_id,
        peer_id=rt.PeerChannel(channel_id=CHANNEL),
        date=0,
        message="",
        entities=[],
        media=rt.MessageMediaDocument(
            document=rt.Document(
                id=99,
                access_hash=1,
                file_reference=b"r",
                date=0,
                mime_type="application/json",
                size=42,
                dc_id=2,
                thumbs=[],
                attributes=[rt.DocumentAttributeFilename(file_name="metadata.json")],
            )
        ),
    )


@pytest.fixture(params=["telethon", "pyrogram"])
def ask(request):
    make, chat = {
        "telethon": (telethon_api, CHANNEL),
        "pyrogram": (pyrogram_api, int(f"-100{CHANNEL}")),
    }[request.param]

    async def run(pins: Pins) -> Any:
        return await make(pins).get_latest_pinned_message(
            GetPinnedMessageReq(chat=chat)
        )

    # Whatever the cache holds must not matter: it says "no such message".
    channel_cache(chat).id[55] = None
    return run


async def test_a_bot_finds_the_pinned_document(ask):
    message = await ask(Pins(55))

    assert message.message_id == 55
    assert (message.document.id, message.document.size) == (99, 42)


async def test_nothing_pinned(ask):
    assert await ask(Pins()) is None


async def test_one_empty_answer_is_not_believed(ask):
    """``None`` leads to a new, empty tree of files, so the channel itself
    has to say that nothing is pinned as well."""
    assert (await ask(Pins(55, direct=False))).message_id == 55
    assert (await ask(Pins(55, full=False))).message_id == 55


async def test_an_unreadable_pinned_message_is_an_error(ask):
    with pytest.raises(TechnicalError, match="55"):
        await ask(Pins(55, direct=False, readable=False))
