import pytest
from pyrogram.raw import types as rt
from telethon.tl import types as tlt

from vulquantafs.backends.telegram.impl.pyrogram import PyrogramAPI
from vulquantafs.backends.telegram.impl.telethon import TelethonAPI
from vulquantafs.errors import TechnicalError


@pytest.mark.parametrize(
    "written", ["1234567890", "-1234567890", "-1001234567890", " 1234567890 "]
)
@pytest.mark.asyncio
async def test_every_way_to_write_the_number_is_the_same_channel(mocker, written):
    assert (
        await TelethonAPI(mocker.AsyncMock()).resolve_channel_id(written) == 1234567890
    )
    assert (
        await PyrogramAPI(mocker.AsyncMock()).resolve_channel_id(written)
        == -1001234567890
    )


@pytest.mark.asyncio
async def test_a_number_that_starts_with_100_keeps_it(mocker):
    api = TelethonAPI(mocker.AsyncMock())
    assert await api.resolve_channel_id("1001234567") == 1001234567


@pytest.mark.parametrize("written", ["my_channel", "@my_channel"])
@pytest.mark.asyncio
async def test_a_public_channel_by_name(mocker, written):
    client = mocker.AsyncMock()
    client.get_entity.return_value = mocker.Mock(spec=tlt.Channel, id=1234567890)
    assert await TelethonAPI(client).resolve_channel_id(written) == 1234567890
    client.get_entity.assert_awaited_once_with("@my_channel")

    client = mocker.AsyncMock()
    client.resolve_peer.return_value = rt.InputPeerChannel(
        channel_id=1234567890, access_hash=0
    )
    # Without -100 Pyrogram would look for a user with this number.
    assert await PyrogramAPI(client).resolve_channel_id(written) == -1001234567890
    client.resolve_peer.assert_awaited_once_with("@my_channel")


@pytest.mark.asyncio
async def test_the_name_of_a_person_is_refused(mocker):
    client = mocker.AsyncMock()
    client.resolve_peer.return_value = rt.InputPeerUser(user_id=1, access_hash=0)
    with pytest.raises(TechnicalError):
        await PyrogramAPI(client).resolve_channel_id("somebody")
