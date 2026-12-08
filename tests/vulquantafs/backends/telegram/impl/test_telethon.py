import asyncio
import time
from typing import Any, cast

import pytest
from unittest.mock import AsyncMock, Mock

from telethon import TelegramClient, functions as tlf
from telethon.sessions import StringSession
from telethon.helpers import TotalList
from telethon import types as tlt
from telethon.errors import (
    FileReferenceExpiredError,
    FloodWaitError,
    RpcCallFailError,
    ServerError,
    SessionPasswordNeededError,
)

from vulquantafs.backends.telegram.impl.telethon import (
    BOT_LOGIN_ATTEMPTS,
    FLOOD_WAIT_MAX_SLEEP,
    DOWNLOAD_REQUEST_SIZE,
    TelethonAPI,
    _is_transient_telegram_login_error,
    Session,
    login_as_account,
    TELEGRAM_DATACENTERS,
    login_as_bots,
    open_extra_connections,
)
from vulquantafs.config import TransferConfig
from vulquantafs.config import (
    AccountConfig,
    BotConfig,
    Config,
    NetworkConfig,
    TelegramConfig,
)
from vulquantafs.errors import TechnicalError, UnDownloadableMessage
from vulquantafs.utils.chunk_cache import ChunkCache
from vulquantafs.utils.message_cache import global_message_cache
from vulquantafs.reqres import (
    DeleteMessagesReq,
    GetMessagesReq,
    SendTextReq,
    EditMessageTextReq,
    EditMessageMediaReq,
    SearchMessageReq,
    GetPinnedMessageReq,
    PinMessageReq,
    SaveFilePartReq,
    SaveBigFilePartReq,
    SendFileReq,
    DownloadFileReq,
    UploadedFile,
    MessageResp,
)


class TestTelethonAPI:
    @pytest.fixture(autouse=True)
    def clean_message_cache(self):
        """Keep the process-wide message cache from leaking between tests."""
        global_message_cache.clear()
        yield
        global_message_cache.clear()

    @pytest.fixture
    def mock_client(self, mocker) -> AsyncMock:
        client = mocker.AsyncMock(spec=TelegramClient)
        client.get_messages = mocker.AsyncMock()
        client.send_message = mocker.AsyncMock()
        client.edit_message = mocker.AsyncMock()
        client.send_file = mocker.AsyncMock()
        client.pin_message = mocker.AsyncMock()
        client.iter_download = mocker.AsyncMock()
        client.delete_messages = mocker.AsyncMock()
        return client

    @pytest.fixture
    def telethon_api(self, mock_client) -> TelethonAPI:
        return TelethonAPI(mock_client)

    async def test_later_upload_part_reconnects_after_telethon_gave_up(
        self, mock_client
    ):
        connected = False

        async def connect():
            nonlocal connected
            connected = True

        mock_client.is_connected.side_effect = lambda: connected
        mock_client.connect.side_effect = connect
        mock_client.return_value = True
        api = TelethonAPI(mock_client)

        results = await asyncio.gather(
            *(
                api.save_file_part(
                    SaveFilePartReq(file_id=1, bytes=b"data", file_part=i)
                )
                for i in range(2)
            )
        )

        assert all(result.success for result in results)
        mock_client.connect.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc_timeout", [0, 120])
    async def test_sender_cancels_request_not_the_caller(
        self, telethon_api, mock_client, mocker, rpc_timeout
    ):
        cfg = Mock()
        cfg.vulquantafs.transfer = TransferConfig.from_dict(
            {"rpc_timeout_s": rpc_timeout}
        )
        mocker.patch(
            "vulquantafs.backends.telegram.interface.get_config", return_value=cfg
        )

        async def disconnected(_req):
            pending = asyncio.get_running_loop().create_future()
            pending.cancel()
            await pending

        mock_client.side_effect = disconnected
        req = SaveFilePartReq(file_id=1, bytes=b"data", file_part=0)
        with pytest.raises(ConnectionError, match="cancelled the request"):
            await telethon_api.save_file_part(req)

        mock_client.side_effect = None
        mock_client.return_value = True
        assert (await telethon_api.save_file_part(req)).success

    @pytest.mark.asyncio
    async def test_cancelling_the_caller_still_stops_the_request(
        self, telethon_api, mock_client
    ):
        started = asyncio.Event()
        closed = asyncio.Event()

        async def wait_for_reply(_req):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        mock_client.side_effect = wait_for_reply
        call = asyncio.create_task(
            telethon_api.save_file_part(
                SaveFilePartReq(file_id=1, bytes=b"data", file_part=0)
            )
        )
        await started.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert closed.is_set()

    @pytest.fixture
    def mock_chat(self, mocker):
        return 123456789  # Use integer as chat ID instead of Mock

    @pytest.fixture
    def mock_message(self, mocker):
        message = mocker.Mock(spec=tlt.Message)
        message.id = 12345
        message.message = "Test message content"
        message.media = None
        return message

    @pytest.fixture
    def mock_document_message(self, mocker):
        document = mocker.Mock(spec=tlt.Document)
        document.size = 1024
        document.id = 98765
        document.access_hash = 123456789
        document.file_reference = b"test_file_reference"
        document.mime_type = "text/plain"

        media = mocker.Mock(spec=tlt.MessageMediaDocument)
        media.document = document

        message = mocker.Mock(spec=tlt.Message)
        message.id = 54321
        message.message = "File message"
        message.media = media
        message.document = document
        return message

    def test_init(self, mock_client):
        api = TelethonAPI(mock_client)
        assert api._client == mock_client

    @pytest.mark.asyncio
    async def test_get_messages_raises_error_on_invalid_response(
        self, telethon_api, mock_chat
    ):
        # Mock invalid response (not TotalList)
        telethon_api._client.get_messages.return_value = []

        req = GetMessagesReq(chat=mock_chat, message_ids=(1, 2, 3))

        with pytest.raises(
            TechnicalError, match="Unexpected response type from get_messages"
        ):
            await telethon_api.get_messages(req)

    @pytest.mark.asyncio
    async def test_get_messages_success_with_cache(
        self, telethon_api, mock_chat, mock_message, mocker
    ):
        # Mock successful response
        total_list = TotalList([mock_message])
        telethon_api._client.get_messages.return_value = total_list

        req = GetMessagesReq(chat=mock_chat, message_ids=(12345,))

        mock_cache = mocker.Mock()
        mock_cache.find_nonexistent.return_value = [12345]
        mock_cache.__setitem__ = mocker.Mock()
        mock_cache.gets.return_value = []

        mock_channel_cache = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.channel_cache"
        )
        mock_cache_instance = mocker.Mock()
        mock_cache_instance.id = mock_cache
        mock_channel_cache.return_value = mock_cache_instance

        result = await telethon_api.get_messages(req)

        telethon_api._client.get_messages.assert_called_once_with(
            entity=tlt.PeerChannel(mock_chat), ids=[12345]
        )
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_get_messages_with_cached_messages(
        self, telethon_api, mock_chat, mocker
    ):
        req = GetMessagesReq(chat=mock_chat, message_ids=(12345,))

        mock_cache = mocker.Mock()
        mock_cache.find_nonexistent.return_value = []  # All messages cached
        mock_cache.gets.return_value = [
            MessageResp(message_id=12345, text="cached", document=None)
        ]

        mock_channel_cache = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.channel_cache"
        )
        mock_cache_instance = mocker.Mock()
        mock_cache_instance.id = mock_cache
        mock_channel_cache.return_value = mock_cache_instance

        result = await telethon_api.get_messages(req)

        # Should not fetch from API if all messages are cached
        telethon_api._client.get_messages.assert_not_called()
        assert len(result) == 1

    def test_transform_messages_with_text_only(self, mock_message):
        messages = [mock_message]

        result = TelethonAPI._transform_messages(messages)

        assert len(result) == 1
        assert result[0] is not None
        assert result[0].message_id == 12345
        assert result[0].text == "Test message content"
        assert result[0].document is None

    def test_transform_messages_with_document(self, mock_document_message):
        messages = [mock_document_message]

        result = TelethonAPI._transform_messages(messages)

        assert len(result) == 1
        assert result[0] is not None
        assert result[0].message_id == 54321
        assert result[0].text == "File message"
        assert result[0].document is not None
        assert result[0].document.size == 1024
        assert result[0].document.id == 98765
        assert result[0].document.mime_type == "text/plain"

    def test_transform_messages_with_none_message(self, mocker):
        mock_msg = mocker.Mock(spec=tlt.Message)
        mock_msg.id = 123
        mock_msg.message = "test"
        mock_msg.media = None
        messages = [None, mock_msg]

        result = TelethonAPI._transform_messages(messages)

        assert len(result) == 2
        assert result[0] is None
        assert result[1] is not None

    def test_transform_messages_with_empty_document(self, mocker):
        empty_doc = mocker.Mock(spec=tlt.DocumentEmpty)
        media = mocker.Mock(spec=tlt.MessageMediaDocument)
        media.document = empty_doc

        message = mocker.Mock(spec=tlt.Message)
        message.id = 123
        message.message = "test"
        message.media = media

        result = TelethonAPI._transform_messages([message])

        assert len(result) == 1
        assert result[0] is not None
        assert result[0].document is None

    @pytest.mark.asyncio
    async def test_send_text(self, telethon_api, mock_chat, mocker):
        mock_sent_message = mocker.Mock()
        mock_sent_message.id = 99999
        telethon_api._client.send_message.return_value = mock_sent_message

        req = SendTextReq(chat=mock_chat, text="Hello World")

        result = await telethon_api.send_text(req)

        telethon_api._client.send_message.assert_called_once_with(
            entity=tlt.PeerChannel(mock_chat), message="Hello World"
        )
        assert result.message_id == 99999

    @pytest.mark.asyncio
    async def test_edit_message_text(self, telethon_api, mock_chat, mocker):
        mock_edited_message = mocker.Mock()
        mock_edited_message.id = 88888
        telethon_api._client.edit_message.return_value = mock_edited_message

        req = EditMessageTextReq(chat=mock_chat, message_id=12345, text="Updated text")

        mock_cache = mocker.Mock()
        mock_cache.__setitem__ = mocker.Mock()

        mock_channel_cache = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.channel_cache"
        )
        mock_cache_instance = mocker.Mock()
        mock_cache_instance.id = mock_cache
        mock_channel_cache.return_value = mock_cache_instance
        result = await telethon_api.edit_message_text(req)

        telethon_api._client.edit_message.assert_called_once_with(
            entity=tlt.PeerChannel(mock_chat), message=12345, text="Updated text"
        )
        mock_cache.__setitem__.assert_called_once_with(12345, None)
        assert result.message_id == 88888

    @pytest.mark.asyncio
    async def test_edit_message_media(self, telethon_api, mock_chat, mocker):
        mock_edited_message = mocker.Mock()
        mock_edited_message.id = 77777
        telethon_api._client.edit_message.return_value = mock_edited_message

        uploaded_file = UploadedFile(id=123, parts=10, name="test.txt")
        req = EditMessageMediaReq(chat=mock_chat, message_id=12345, file=uploaded_file)

        mock_cache = mocker.Mock()
        mock_cache.__setitem__ = mocker.Mock()

        mock_channel_cache = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.channel_cache"
        )
        mock_cache_instance = mocker.Mock()
        mock_cache_instance.id = mock_cache
        mock_channel_cache.return_value = mock_cache_instance
        result = await telethon_api.edit_message_media(req)

        telethon_api._client.edit_message.assert_called_once()
        call_args = telethon_api._client.edit_message.call_args
        assert call_args[1]["entity"] == tlt.PeerChannel(mock_chat)
        assert call_args[1]["message"] == 12345
        assert isinstance(call_args[1]["file"], tlt.InputFile)
        mock_cache.__setitem__.assert_called_once_with(12345, None)
        assert result.message_id == 77777

    @pytest.mark.asyncio
    async def test_search_messages(self, telethon_api, mock_chat, mock_message, mocker):
        total_list = TotalList([mock_message])
        telethon_api._client.get_messages.return_value = total_list

        req = SearchMessageReq(chat=mock_chat, search="test query")

        mock_channel_cache = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.channel_cache"
        )
        mock_search_cache = mocker.Mock()
        mock_search_cache.__contains__ = mocker.Mock(return_value=False)
        mock_search_cache.__setitem__ = mocker.Mock()
        expected_result = (mocker.Mock(),)  # Tuple of transformed messages
        mock_search_cache.__getitem__ = mocker.Mock(return_value=expected_result)

        mock_cache_instance = mocker.Mock()
        mock_cache_instance.search = mock_search_cache
        mock_channel_cache.return_value = mock_cache_instance

        result = await telethon_api.search_messages(req)

        telethon_api._client.get_messages.assert_called_once_with(
            entity=tlt.PeerChannel(mock_chat), search="test query"
        )
        assert len(result) >= 0

    @pytest.mark.asyncio
    async def test_search_messages_with_cache(self, telethon_api, mock_chat, mocker):
        req = SearchMessageReq(chat=mock_chat, search="cached query")
        cached_result = (MessageResp(message_id=1, text="cached", document=None),)

        mock_channel_cache = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.channel_cache"
        )
        mock_search_cache = mocker.Mock()
        mock_search_cache.__contains__ = mocker.Mock(return_value=True)
        mock_search_cache.__getitem__ = mocker.Mock(return_value=cached_result)

        mock_cache_instance = mocker.Mock()
        mock_cache_instance.search = mock_search_cache
        mock_channel_cache.return_value = mock_cache_instance

        result = await telethon_api.search_messages(req)

        telethon_api._client.get_messages.assert_not_called()
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_pinned_messages(self, telethon_api, mock_chat, mock_message):
        total_list = TotalList([mock_message])
        telethon_api._client.get_messages.return_value = total_list

        req = GetPinnedMessageReq(chat=mock_chat)

        result = await telethon_api.get_pinned_messages(req)

        telethon_api._client.get_messages.assert_called_once()
        call_args = telethon_api._client.get_messages.call_args
        assert call_args[1]["entity"] == tlt.PeerChannel(mock_chat)
        assert isinstance(call_args[1]["filter"], tlt.InputMessagesFilterPinned)
        assert len(result) >= 0

    @pytest.mark.asyncio
    async def test_delete_messages(self, telethon_api, mock_chat, mocker):
        mock_cache = mocker.Mock()
        mock_cache.__setitem__ = mocker.Mock()

        mock_channel_cache = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.channel_cache"
        )
        mock_cache_instance = mocker.Mock()
        mock_cache_instance.id = mock_cache
        mock_channel_cache.return_value = mock_cache_instance

        req = DeleteMessagesReq(chat=mock_chat, message_ids=(11, 22, 33))
        await telethon_api.delete_messages(req)

        telethon_api._client.delete_messages.assert_called_once_with(
            entity=tlt.PeerChannel(channel_id=mock_chat), message_ids=[11, 22, 33]
        )
        assert mock_cache.__setitem__.call_count == 3

    @pytest.mark.asyncio
    async def test_delete_messages_empty_is_noop(self, telethon_api, mock_chat):
        req = DeleteMessagesReq(chat=mock_chat, message_ids=())
        await telethon_api.delete_messages(req)

        telethon_api._client.delete_messages.assert_not_called()

    @pytest.mark.asyncio
    async def test_pin_message(self, telethon_api, mock_chat):
        req = PinMessageReq(chat=mock_chat, message_id=12345)

        await telethon_api.pin_message(req)

        telethon_api._client.pin_message.assert_called_once_with(
            entity=tlt.PeerChannel(mock_chat), message=12345, notify=False
        )

    @pytest.mark.asyncio
    async def test_save_big_file_part(self, telethon_api):
        req = SaveBigFilePartReq(
            file_id=123, file_part=1, bytes=b"test data", file_total_parts=10
        )

        telethon_api._client.return_value = True

        result = await telethon_api.save_big_file_part(req)

        telethon_api._client.assert_called_once()
        assert result.success is True

    @pytest.mark.asyncio
    async def test_save_file_part(self, telethon_api):
        req = SaveFilePartReq(file_id=123, file_part=1, bytes=b"test data")

        telethon_api._client.return_value = True

        result = await telethon_api.save_file_part(req)

        telethon_api._client.assert_called_once()
        assert result.success is True

    @pytest.mark.asyncio
    async def test_send_big_file(self, telethon_api, mock_chat, mocker):
        mock_sent_message = mocker.Mock(spec=tlt.Message)
        mock_sent_message.id = 66666
        telethon_api._client.send_file.return_value = mock_sent_message

        uploaded_file = UploadedFile(id=123, parts=10, name="big_file.zip")
        req = SendFileReq(
            chat=mock_chat, file=uploaded_file, name="big_file.zip", caption="Big file"
        )

        result = await telethon_api.send_big_file(req)

        telethon_api._client.send_file.assert_called_once()
        call_args = telethon_api._client.send_file.call_args
        assert call_args[1]["entity"] == tlt.PeerChannel(mock_chat)
        assert isinstance(call_args[1]["file"], tlt.InputFileBig)
        assert call_args[1]["caption"] == "Big file"
        assert call_args[1]["force_document"] is True
        assert result.message_id == 66666

    @pytest.mark.asyncio
    async def test_send_big_file_invalid_response(self, telethon_api, mock_chat):
        telethon_api._client.send_file.return_value = "invalid response"

        uploaded_file = UploadedFile(id=123, parts=10, name="test.txt")
        req = SendFileReq(
            chat=mock_chat, file=uploaded_file, name="test.txt", caption="Test"
        )

        with pytest.raises(
            TechnicalError, match="Unexpected response type from send_file"
        ):
            await telethon_api.send_big_file(req)

    @pytest.mark.asyncio
    async def test_send_small_file(self, telethon_api, mock_chat, mocker):
        mock_sent_message = mocker.Mock(spec=tlt.Message)
        mock_sent_message.id = 55555
        telethon_api._client.send_file.return_value = mock_sent_message

        uploaded_file = UploadedFile(id=123, parts=3, name="small_file.txt")
        req = SendFileReq(
            chat=mock_chat,
            file=uploaded_file,
            name="small_file.txt",
            caption="Small file",
        )

        result = await telethon_api.send_small_file(req)

        telethon_api._client.send_file.assert_called_once()
        call_args = telethon_api._client.send_file.call_args
        assert call_args[1]["entity"] == tlt.PeerChannel(mock_chat)
        assert isinstance(call_args[1]["file"], tlt.InputFile)
        assert call_args[1]["caption"] == "Small file"
        assert call_args[1]["force_document"] is True
        assert result.message_id == 55555

    @pytest.mark.asyncio
    async def test_send_small_file_invalid_response(self, telethon_api, mock_chat):
        telethon_api._client.send_file.return_value = None

        uploaded_file = UploadedFile(id=123, parts=3, name="test.txt")
        req = SendFileReq(
            chat=mock_chat, file=uploaded_file, name="test.txt", caption="Test"
        )

        with pytest.raises(
            TechnicalError, match="Unexpected response type from send_file"
        ):
            await telethon_api.send_small_file(req)

    @pytest.mark.asyncio
    async def test_download_file_success(
        self, telethon_api, mock_chat, mock_document_message
    ):
        total_list = TotalList([mock_document_message])
        telethon_api._client.get_messages.return_value = total_list

        async def mock_iter_download(*args, **kwargs):
            yield b"chunk1"
            yield b"chunk2"
            yield b"chunk3"

        telethon_api._client.iter_download = mock_iter_download

        req = DownloadFileReq(chat=mock_chat, message_id=54321, begin=0, end=17)

        result = await telethon_api.download_file(req)

        telethon_api._client.get_messages.assert_called_once_with(
            entity=tlt.PeerChannel(mock_chat), ids=[54321]
        )
        assert result.size == 18  # end - begin + 1

        # Test the async iterator
        chunks = []
        async for chunk in result.chunks:
            chunks.append(chunk)
        assert chunks == [b"chunk1", b"chunk2", b"chunk3"]

    @pytest.mark.asyncio
    async def test_download_file_resolves_the_message_only_once(
        self, telethon_api, mock_chat, mock_document_message
    ):
        """Range requests should not each pay for resolving the message."""
        telethon_api._client.get_messages.return_value = TotalList(
            [mock_document_message]
        )

        async def mock_iter_download(*_args, **_kwargs):
            yield b"chunk"

        telethon_api._client.iter_download = mock_iter_download

        for begin in (0, DOWNLOAD_REQUEST_SIZE):
            resp = await telethon_api.download_file(
                DownloadFileReq(
                    chat=mock_chat,
                    message_id=54321,
                    begin=begin,
                    end=begin + 4,
                )
            )
            async for _ in resp.chunks:
                pass

        assert telethon_api._client.get_messages.call_count == 1

    async def test_download_file_reconnects_a_stale_transfer_client(
        self, mock_client, mock_chat, mock_document_message, mocker
    ):
        reader = mocker.Mock(spec=TelegramClient)
        connected = False

        async def connect():
            nonlocal connected
            connected = True

        async def download(**_kwargs):
            if not connected:
                raise ConnectionError("Cannot send requests while disconnected")
            yield b"payload"

        reader.is_connected.side_effect = lambda: connected
        reader.connect.side_effect = connect
        reader.iter_download = download
        mock_client.get_messages.return_value = TotalList([mock_document_message])
        api = TelethonAPI(mock_client, [reader])
        # The metadata client was already used by the preceding transfer.
        assert api._transfer_client is mock_client
        req = DownloadFileReq(chat=mock_chat, message_id=54321, begin=1, end=4)
        resp = await api.download_file(req)

        assert b"".join([chunk async for chunk in resp.chunks]) == b"aylo"
        reader.connect.assert_awaited_once()
        cast(Any, mock_client.connect).assert_not_awaited()

    @pytest.mark.parametrize("cancel_rpc", [False, True])
    async def test_download_file_resumes_at_exact_byte_after_disconnect(
        self, telethon_api, mock_client, mock_chat, mock_document_message, cancel_rpc
    ):
        mock_client.get_messages.return_value = TotalList([mock_document_message])
        connected = True
        offsets = []
        closed = []

        async def connect():
            nonlocal connected
            connected = True

        async def download(*, offset, **_kwargs):
            nonlocal connected
            offsets.append(offset)
            attempt = len(offsets)
            try:
                if attempt == 1:
                    yield b"0123456"
                    connected = False
                    if cancel_rpc:
                        rpc = asyncio.get_running_loop().create_future()
                        rpc.cancel()
                        await rpc
                    raise ConnectionError("Cannot send requests while disconnected")
                assert connected
                yield b"0123456789abcdef"
            finally:
                closed.append(attempt)

        mock_client.is_connected.side_effect = lambda: connected
        mock_client.connect.side_effect = connect
        mock_client.iter_download = download
        begin = DOWNLOAD_REQUEST_SIZE + 3
        resp = await telethon_api.download_file(
            DownloadFileReq(
                chat=mock_chat, message_id=54321, begin=begin, end=begin + 9
            )
        )

        assert [chunk async for chunk in resp.chunks] == [b"3456", b"789abc"]
        assert offsets == [DOWNLOAD_REQUEST_SIZE, DOWNLOAD_REQUEST_SIZE]
        assert closed == [1, 2]
        mock_client.connect.assert_awaited_once()

    async def test_download_file_does_not_retry_when_the_reader_is_cancelled(
        self, telethon_api, mock_client, mock_chat, mock_document_message
    ):
        mock_client.get_messages.return_value = TotalList([mock_document_message])
        started = asyncio.Event()
        never = asyncio.Event()
        attempts = 0

        async def download(**_kwargs):
            nonlocal attempts
            attempts += 1
            started.set()
            await never.wait()
            yield b"unreachable"

        mock_client.iter_download = download
        resp = await telethon_api.download_file(
            DownloadFileReq(chat=mock_chat, message_id=54321, begin=0, end=1)
        )
        call = asyncio.create_task(resp.chunks.__anext__())
        await asyncio.wait_for(started.wait(), 1)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert attempts == 1
        cast(Any, mock_client.connect).assert_not_awaited()

    @pytest.mark.asyncio
    async def test_download_file_refreshes_an_expired_file_reference(
        self, telethon_api, mock_chat, mock_document_message
    ):
        """A stale cached reference is re-resolved and the stream resumes."""
        telethon_api._client.get_messages.return_value = TotalList(
            [mock_document_message]
        )

        attempts = []
        begin = 2 * DOWNLOAD_REQUEST_SIZE + 5

        def mock_iter_download(*_args, **kwargs):
            attempts.append(kwargs["offset"])

            async def gen():
                # Both attempts start at the aligned offset; what is
                # served before the wanted byte is dropped by the caller.
                if len(attempts) == 1:
                    yield b"_____aaa"
                    raise FileReferenceExpiredError(request=None)
                yield b"________bbb"

            return gen()

        telethon_api._client.iter_download = mock_iter_download

        resp = await telethon_api.download_file(
            DownloadFileReq(
                chat=mock_chat, message_id=54321, begin=begin, end=begin + 5
            )
        )
        chunks = [chunk async for chunk in resp.chunks]

        assert chunks == [b"aaa", b"bbb"]
        # The retry picks up where the failed stream stopped: same aligned
        # request, the three bytes already delivered are skipped ...
        assert attempts == [2 * DOWNLOAD_REQUEST_SIZE] * 2
        # ... and only after re-resolving the message.
        assert telethon_api._client.get_messages.call_count == 2

    @pytest.mark.asyncio
    async def test_download_file_starts_requests_on_an_aligned_offset(
        self, telethon_api, mock_chat, mock_document_message
    ):
        """A getFile request must not straddle a 1 MiB boundary, or Telegram
        cuts the reply there and Telethon takes that for the end of the
        file. Requests start at a multiple of their size instead, and the
        bytes before the wanted offset are dropped -- across chunks too."""
        telethon_api._client.get_messages.return_value = TotalList(
            [mock_document_message]
        )

        calls = []

        def mock_iter_download(*_args, **kwargs):
            calls.append(kwargs)

            async def gen():
                yield b"ab"
                yield b"cd"
                yield b"efgh"
                yield b"ijkl"

            return gen()

        telethon_api._client.iter_download = mock_iter_download

        begin = 2 * DOWNLOAD_REQUEST_SIZE + 3
        resp = await telethon_api.download_file(
            DownloadFileReq(
                chat=mock_chat, message_id=54321, begin=begin, end=begin + 6
            )
        )
        chunks = [chunk async for chunk in resp.chunks]

        assert len(calls) == 1
        assert calls[0]["offset"] == 2 * DOWNLOAD_REQUEST_SIZE
        assert calls[0]["request_size"] == DOWNLOAD_REQUEST_SIZE
        assert chunks == [b"d", b"efgh", b"ij"]

    @pytest.mark.asyncio
    async def test_download_file_fails_when_the_stream_ends_early(
        self, telethon_api, mock_chat, mock_document_message
    ):
        """Fewer bytes than the range is an error, not a shorter file."""
        telethon_api._client.get_messages.return_value = TotalList(
            [mock_document_message]
        )

        async def mock_iter_download(*_args, **_kwargs):
            yield b"12345678"

        telethon_api._client.iter_download = mock_iter_download

        resp = await telethon_api.download_file(
            DownloadFileReq(chat=mock_chat, message_id=54321, begin=0, end=99)
        )

        served = []
        with pytest.raises(TechnicalError, match="ended after 8 of 100 bytes"):
            async for chunk in resp.chunks:
                served.append(chunk)
        assert served == [b"12345678"]

    @pytest.mark.asyncio
    async def test_download_file_gives_up_on_a_second_expiry(
        self, telethon_api, mock_chat, mock_document_message
    ):
        telethon_api._client.get_messages.return_value = TotalList(
            [mock_document_message]
        )

        def mock_iter_download(*_args, **_kwargs):
            async def gen():
                raise FileReferenceExpiredError(request=None)
                yield b""  # pragma: no cover - unreachable, keeps this a generator

            return gen()

        telethon_api._client.iter_download = mock_iter_download

        resp = await telethon_api.download_file(
            DownloadFileReq(chat=mock_chat, message_id=54321, begin=0, end=5)
        )

        with pytest.raises(FileReferenceExpiredError):
            async for _ in resp.chunks:
                pass

    @pytest.mark.asyncio
    async def test_download_file_message_without_document(
        self, telethon_api, mock_chat, mock_message
    ):
        total_list = TotalList([mock_message])  # message without document
        telethon_api._client.get_messages.return_value = total_list

        req = DownloadFileReq(chat=mock_chat, message_id=12345, begin=0, end=99)

        with pytest.raises(UnDownloadableMessage):
            await telethon_api.download_file(req)

    @pytest.mark.asyncio
    async def test_download_file_invalid_range(
        self, telethon_api, mock_chat, mock_document_message
    ):
        total_list = TotalList([mock_document_message])
        telethon_api._client.get_messages.return_value = total_list

        async def mock_iter_download(*args, **kwargs):
            yield b"chunk1"

        telethon_api._client.iter_download = mock_iter_download

        req = DownloadFileReq(chat=mock_chat, message_id=54321, begin=100, end=50)

        result = await telethon_api.download_file(req)

        # The error should be raised when iterating through chunks
        with pytest.raises(TechnicalError, match="Invalid range"):
            async for chunk in result.chunks:
                pass

    @pytest.mark.asyncio
    async def test_download_file_trims_a_chunk_larger_than_the_range(
        self, telethon_api, mock_chat, mock_document_message
    ):
        total_list = TotalList([mock_document_message])
        telethon_api._client.get_messages.return_value = total_list

        async def mock_iter_download(*args, **kwargs):
            yield b"very_long_chunk_that_exceeds_remaining_bytes"

        telethon_api._client.iter_download = mock_iter_download

        req = DownloadFileReq(
            chat=mock_chat,
            message_id=54321,
            begin=0,
            end=9,  # Only 10 bytes needed
        )

        result = await telethon_api.download_file(req)

        chunks = []
        async for chunk in result.chunks:
            chunks.append(chunk)

        # Should truncate the chunk to exactly 10 bytes
        assert len(chunks[0]) == 10


class TestSession:
    @pytest.fixture
    def session_file_path(self, tmp_path) -> str:
        return str(tmp_path / "test_session.txt")

    @pytest.fixture
    def session(self, session_file_path: str) -> Session:
        return Session(session_file_path)

    def test_init(self, session_file_path):
        session = Session(session_file_path)
        assert session.session_file == session_file_path

    def test_get_existing_session(self, session, session_file_path, mocker):
        # Create session file with a valid telethon session string
        # Using a mock valid session string format
        with open(session_file_path, "w") as f:
            f.write("1AgAOMTQ5LjE1NC4xNzUuNTABuwIZRrSMhkWR8W3UD3Zfz1UY-")

        mocker.patch("telethon.sessions.StringSession.__init__", return_value=None)
        result = session.get()
        assert result is not None

    def test_get_nonexistent_session(self, session):
        result = session.get()
        assert result is None

    def test_save_multibot_creates_directory(self, tmp_path):
        session_dir = tmp_path / "sessions"
        session_file = session_dir / "bot123.session"
        session = Session(str(session_file))

        session.save_multibot("test_session_string")

        assert session_dir.exists()
        assert session_file.exists()
        with open(session_file, "r") as f:
            assert f.read() == "test_session_string"

    def test_save_multibot_existing_file_as_directory_raises_error(self, tmp_path):
        # Create a file where directory should be
        session_dir_path = tmp_path / "session_file"
        session_dir_path.write_text("existing file")

        session_file = session_dir_path / "bot123.session"
        session = Session(str(session_file))

        with pytest.raises(
            Exception, match="is a session file which only supports one bot session"
        ):
            session.save_multibot("test_session_string")

    def test_save_creates_directory_if_needed(self, tmp_path):
        session_dir = tmp_path / "new_dir"
        session_file = session_dir / "session.txt"
        session = Session(str(session_file))

        session.save("test_session_string")

        assert session_dir.exists()
        assert session_file.exists()
        with open(session_file, "r") as f:
            assert f.read() == "test_session_string"

    def test_save_overwrites_existing_file(self, session, session_file_path):
        # Create existing file
        with open(session_file_path, "w") as f:
            f.write("old_session")

        session.save("new_session_string")

        with open(session_file_path, "r") as f:
            assert f.read() == "new_session_string"


class TestLoginAsAccount:
    @pytest.fixture
    def mock_config(self, mocker):
        config = mocker.Mock(spec=Config)
        config.network = mocker.Mock(spec=NetworkConfig)
        config.network.telegram = None
        config.telegram = mocker.Mock(spec=TelegramConfig)
        config.telegram.account = mocker.Mock(spec=AccountConfig)
        config.telegram.account.session_file = "/path/to/account.session"
        config.telegram.api_id = 12345
        config.telegram.api_hash = "test_api_hash"
        config.network = mocker.Mock(spec=NetworkConfig)
        config.network.telegram = None
        return config

    @pytest.mark.asyncio
    async def test_login_as_account_no_account_config(self, mocker):
        config = mocker.Mock(spec=Config)
        config.network = mocker.Mock(spec=NetworkConfig)
        config.network.telegram = None
        config.telegram = mocker.Mock(spec=TelegramConfig)
        config.telegram.account = None

        with pytest.raises(TechnicalError, match="Account configuration is missing"):
            await login_as_account(config)

    @pytest.mark.asyncio
    async def test_login_as_account_with_existing_session(self, mock_config, mocker):
        mock_session_string = mocker.Mock(spec=StringSession)
        mock_client = mocker.Mock(spec=TelegramClient)
        mock_user = mocker.Mock(spec=tlt.User)
        mock_user.username = "testuser"

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )

        mock_session_instance = MockSession.return_value
        mock_session_instance.get.return_value = mock_session_string

        MockTelegramClient.return_value = mock_client
        mock_client.connect = mocker.AsyncMock()
        mock_client.get_me = mocker.AsyncMock(return_value=mock_user)

        result = await login_as_account(mock_config)

        MockTelegramClient.assert_called_once_with(
            mock_session_string,
            12345,
            "test_api_hash",
            receive_updates=False,
        )
        mock_client.connect.assert_called_once()
        assert result == mock_client

    @pytest.mark.asyncio
    async def test_login_as_account_goes_through_the_configured_proxy(
        self, mock_config, mocker
    ):
        mock_session_string = mocker.Mock(spec=StringSession)
        mock_client = mocker.Mock(spec=TelegramClient)
        mock_user = mocker.Mock(spec=tlt.User)
        mock_user.username = "testuser"

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.telethon_proxy",
            return_value=("socks5", "proxy.example", 1080, True, None, None),
        )
        MockSession.return_value.get.return_value = mock_session_string
        MockTelegramClient.return_value = mock_client
        mock_client.connect = mocker.AsyncMock()
        mock_client.get_me = mocker.AsyncMock(return_value=mock_user)

        await login_as_account(mock_config)

        MockTelegramClient.assert_called_once_with(
            mock_session_string,
            12345,
            "test_api_hash",
            receive_updates=False,
            proxy=("socks5", "proxy.example", 1080, True, None, None),
        )

    @pytest.mark.asyncio
    async def test_login_as_account_new_session_success(self, mock_config, mocker):
        mock_client = mocker.Mock(spec=TelegramClient)
        mock_user = mocker.Mock(spec=tlt.User)
        mock_user.username = "newuser"
        mock_sms_req = mocker.Mock()
        mock_sms_req.phone_code_hash = "test_hash"

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )
        mock_input = mocker.patch("builtins.input")

        mock_session_instance = MockSession.return_value
        mock_session_instance.get.return_value = None
        mock_session_instance.save = mocker.Mock()

        MockTelegramClient.return_value = mock_client
        mock_client.connect = mocker.AsyncMock()
        mock_client.send_code_request = mocker.AsyncMock(return_value=mock_sms_req)
        mock_client.sign_in = mocker.AsyncMock()
        mock_client.get_me = mocker.AsyncMock(return_value=mock_user)
        mock_client.session = mocker.Mock()
        mock_client.session.save.return_value = "new_session_string"

        mock_input.side_effect = ["+1234567890", "123456"]

        result = await login_as_account(mock_config)

        mock_client.send_code_request.assert_called_once_with(
            "+1234567890", force_sms=False
        )
        mock_client.sign_in.assert_called_once_with(
            phone="+1234567890", code="123456", phone_code_hash="test_hash"
        )
        mock_session_instance.save.assert_called_once_with("new_session_string")
        assert result == mock_client

    @pytest.mark.asyncio
    async def test_login_as_account_with_2fa(self, mock_config, mocker):
        mock_client = mocker.Mock(spec=TelegramClient)
        mock_user = mocker.Mock(spec=tlt.User)
        mock_user.username = "user2fa"
        mock_sms_req = mocker.Mock()
        mock_sms_req.phone_code_hash = "test_hash"

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )
        mock_input = mocker.patch("builtins.input")

        mock_session_instance = MockSession.return_value
        mock_session_instance.get.return_value = None
        mock_session_instance.save = mocker.Mock()

        MockTelegramClient.return_value = mock_client
        mock_client.connect = mocker.AsyncMock()
        mock_client.send_code_request = mocker.AsyncMock(return_value=mock_sms_req)

        # First sign_in raises SessionPasswordNeededError, second succeeds
        mock_client.sign_in = mocker.AsyncMock(
            side_effect=[SessionPasswordNeededError("Mock request"), None]
        )
        mock_client.get_me = mocker.AsyncMock(return_value=mock_user)
        mock_client.session = mocker.Mock()
        mock_client.session.save.return_value = "new_session_string"

        mock_input.side_effect = ["+1234567890", "123456", "2fa_password"]

        result = await login_as_account(mock_config)

        assert mock_client.sign_in.call_count == 2
        # First call with phone and code
        first_call = mock_client.sign_in.call_args_list[0]
        assert first_call[1]["phone"] == "+1234567890"
        assert first_call[1]["code"] == "123456"
        # Second call with 2FA password
        second_call = mock_client.sign_in.call_args_list[1]
        assert second_call[1]["password"] == "2fa_password"
        assert result == mock_client

    @pytest.mark.asyncio
    async def test_login_as_account_sign_in_error(self, mock_config, mocker):
        mock_client = mocker.Mock(spec=TelegramClient)
        mock_sms_req = mocker.Mock()
        mock_sms_req.phone_code_hash = "test_hash"

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )
        mock_input = mocker.patch("builtins.input")

        mock_session_instance = MockSession.return_value
        mock_session_instance.get.return_value = None

        MockTelegramClient.return_value = mock_client
        mock_client.connect = mocker.AsyncMock()
        mock_client.send_code_request = mocker.AsyncMock(return_value=mock_sms_req)
        mock_client.sign_in = mocker.AsyncMock(side_effect=Exception("Sign in failed"))

        mock_input.side_effect = ["+1234567890", "123456"]

        with pytest.raises(Exception, match="Sign in failed"):
            await login_as_account(mock_config)

    @pytest.mark.asyncio
    async def test_login_as_account_no_username(self, mock_config, mocker):
        mock_client = mocker.Mock(spec=TelegramClient)
        mock_user = mocker.Mock(spec=tlt.User)
        mock_user.username = None

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )
        mock_logger = mocker.patch("vulquantafs.backends.telegram.impl.telethon.logger")

        mock_session_instance = MockSession.return_value
        mock_session_instance.get.return_value = mocker.Mock(spec=StringSession)

        MockTelegramClient.return_value = mock_client
        mock_client.connect = mocker.AsyncMock()
        mock_client.get_me = mocker.AsyncMock(return_value=mock_user)

        result = await login_as_account(mock_config)

        mock_logger.warning.assert_called_once_with(
            "logged in as account, but no username found"
        )
        assert result == mock_client


class TestLoginAsBots:
    @pytest.fixture
    def mock_config(self, mocker):
        config = mocker.Mock(spec=Config)
        config.network = mocker.Mock(spec=NetworkConfig)
        config.network.telegram = None
        config.telegram = mocker.Mock(spec=TelegramConfig)
        config.telegram.api_id = 12345
        config.telegram.api_hash = "test_api_hash"
        config.telegram.bot = mocker.Mock(spec=BotConfig)
        config.telegram.bot.session_file = "/path/to/bots"
        config.telegram.bot.tokens = ["123:token1", "456:token2"]
        config.telegram.bot.login_timeout_s = 20
        config.telegram.bot.token = None  # Using tokens list
        config.network = mocker.Mock(spec=NetworkConfig)
        config.network.telegram = None
        return config

    @pytest.fixture
    def mock_config_single_token(self, mocker):
        config = mocker.Mock(spec=Config)
        config.network = mocker.Mock(spec=NetworkConfig)
        config.network.telegram = None
        config.telegram = mocker.Mock(spec=TelegramConfig)
        config.telegram.api_id = 12345
        config.telegram.api_hash = "test_api_hash"
        config.telegram.bot = mocker.Mock(spec=BotConfig)
        config.telegram.bot.session_file = "/path/to/bots"
        config.telegram.bot.tokens = None
        config.telegram.bot.token = "789:single_token"
        config.telegram.bot.login_timeout_s = 20
        return config

    @pytest.mark.asyncio
    async def test_login_as_bots_multiple_tokens(self, mock_config, mocker):
        mock_clients = [
            mocker.Mock(spec=TelegramClient),
            mocker.Mock(spec=TelegramClient),
        ]
        mock_users = [mocker.Mock(spec=tlt.User), mocker.Mock(spec=tlt.User)]
        mock_users[0].username = "bot1"
        mock_users[1].username = "bot2"

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )
        mock_session_instances = [mocker.Mock(), mocker.Mock()]
        MockSession.side_effect = mock_session_instances

        # Both sessions don't exist
        mock_session_instances[0].get.return_value = None
        mock_session_instances[1].get.return_value = None

        MockTelegramClient.side_effect = mock_clients

        for i, client in enumerate(mock_clients):
            client.connect = mocker.AsyncMock()
            client.start = mocker.AsyncMock()
            client.get_me = mocker.AsyncMock(return_value=mock_users[i])
            client.session = mocker.Mock()
            client.session.save.return_value = f"session_string_{i}"
            mock_session_instances[i].save_multibot = mocker.Mock()

        result = await login_as_bots(mock_config)

        assert len(result) == 2
        assert result == mock_clients
        assert all(
            call.kwargs["receive_updates"] is False
            for call in MockTelegramClient.call_args_list
        )

        # Verify both clients were started with their tokens
        mock_clients[0].start.assert_called_once_with(bot_token="123:token1")
        mock_clients[1].start.assert_called_once_with(bot_token="456:token2")

    @pytest.mark.asyncio
    async def test_login_as_bots_single_token(self, mock_config_single_token, mocker):
        mock_client = mocker.Mock(spec=TelegramClient)
        mock_user = mocker.Mock(spec=tlt.User)
        mock_user.username = "singlebot"

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )
        mock_session_instance = mocker.Mock()
        MockSession.return_value = mock_session_instance
        mock_session_instance.get.return_value = None

        MockTelegramClient.return_value = mock_client
        mock_client.connect = mocker.AsyncMock()
        mock_client.start = mocker.AsyncMock()
        mock_client.get_me = mocker.AsyncMock(return_value=mock_user)
        mock_client.session = mocker.Mock()
        mock_client.session.save.return_value = "session_string"
        mock_session_instance.save_multibot = mocker.Mock()

        result = await login_as_bots(mock_config_single_token)

        assert len(result) == 1
        assert result[0] == mock_client
        mock_client.start.assert_called_once_with(bot_token="789:single_token")

    @pytest.mark.asyncio
    async def test_login_as_bots_with_existing_session(
        self, mock_config_single_token, mocker
    ):
        mock_client = mocker.Mock(spec=TelegramClient)
        mock_user = mocker.Mock(spec=tlt.User)
        mock_user.username = "existingbot"
        existing_session = mocker.Mock(spec=StringSession)

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )
        mock_session_instance = mocker.Mock()
        MockSession.return_value = mock_session_instance
        mock_session_instance.get.return_value = existing_session

        MockTelegramClient.return_value = mock_client
        mock_client.connect = mocker.AsyncMock()
        mock_client.start = mocker.AsyncMock()  # Should not be called
        mock_client.get_me = mocker.AsyncMock(return_value=mock_user)

        result = await login_as_bots(mock_config_single_token)

        MockTelegramClient.assert_called_once_with(
            existing_session,
            12345,
            "test_api_hash",
            receive_updates=False,
        )
        mock_client.connect.assert_called_once()
        mock_client.start.assert_not_called()  # Should not start if session exists
        assert result[0] == mock_client

    @pytest.mark.asyncio
    async def test_login_as_bots_no_username(self, mock_config_single_token, mocker):
        mock_client = mocker.Mock(spec=TelegramClient)
        mock_user = mocker.Mock(spec=tlt.User)
        mock_user.username = None

        MockSession = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.Session"
        )
        MockTelegramClient = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient"
        )
        mock_logger = mocker.patch("vulquantafs.backends.telegram.impl.telethon.logger")

        mock_session_instance = mocker.Mock()
        MockSession.return_value = mock_session_instance
        mock_session_instance.get.return_value = None

        MockTelegramClient.return_value = mock_client
        mock_client.connect = mocker.AsyncMock()
        mock_client.start = mocker.AsyncMock()
        mock_client.get_me = mocker.AsyncMock(return_value=mock_user)
        mock_client.session = mocker.Mock()
        mock_client.session.save.return_value = "session_string"
        mock_session_instance.save_multibot = mocker.Mock()

        result = await login_as_bots(mock_config_single_token)

        mock_logger.warning.assert_called_once_with(
            "logged in as bot, but no username found"
        )
        assert result[0] == mock_client

    @pytest.mark.parametrize("blocked_call", ["connect", "get_me"])
    async def test_stalled_bot_does_not_stop_a_healthy_one(
        self, mock_config, mocker, caplog, blocked_call
    ):
        mock_config.telegram.bot.login_timeout_s = 0.05
        mocker.patch("vulquantafs.backends.telegram.impl.telethon.Session")
        blocked, ready = [mocker.AsyncMock(spec=TelegramClient) for _ in range(2)]
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            side_effect=[blocked, ready],
        )
        cancelled = asyncio.Event()

        async def stall():
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        getattr(blocked, blocked_call).side_effect = stall
        blocked.disconnect = mocker.AsyncMock()

        async with asyncio.timeout(1):
            assert await login_as_bots(mock_config) == [ready]

        assert cancelled.is_set()
        blocked.disconnect.assert_awaited_once()
        ready.get_me.assert_awaited_once()
        assert "Telegram bot 123 not ready (TimeoutError" in caplog.text
        assert "token1" not in caplog.text

    async def test_no_healthy_bot_fails_explicitly(
        self, mock_config_single_token, mocker
    ):
        mocker.patch("vulquantafs.backends.telegram.impl.telethon.Session")
        offline = mocker.AsyncMock(spec=TelegramClient)
        offline.connect.side_effect = ConnectionError("handshake failed")
        offline.disconnect = mocker.AsyncMock()
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            return_value=offline,
        )

        with pytest.raises(
            TechnicalError, match="None of the configured Telegram bots"
        ):
            await login_as_bots(mock_config_single_token)

        offline.disconnect.assert_awaited_once()

    async def test_invalid_bot_credentials_are_not_hidden(self, mock_config, mocker):
        mocker.patch("vulquantafs.backends.telegram.impl.telethon.Session")
        invalid, ready = [mocker.AsyncMock(spec=TelegramClient) for _ in range(2)]
        invalid.connect.side_effect = ValueError("invalid session")
        invalid.disconnect = mocker.AsyncMock()
        ready.disconnect = mocker.AsyncMock()
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            side_effect=[invalid, ready],
        )

        with pytest.raises(ValueError, match="invalid session"):
            await login_as_bots(mock_config)

        invalid.disconnect.assert_awaited_once()
        ready.disconnect.assert_awaited_once()

    @pytest.fixture(autouse=True)
    def fast_login(self, mocker):
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.BOT_LOGIN_STAGGER_SECONDS",
            0,
        )
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.BOT_LOGIN_RETRY_DELAY", 0
        )

    def test_a_proxy_reply_is_transient(self):
        from python_socks._errors import ProxyError

        assert _is_transient_telegram_login_error(
            ProxyError("Host unreachable", error_code=4)
        )
        assert not _is_transient_telegram_login_error(
            ProxyError("Connection not allowed by ruleset", error_code=2)
        )

    def test_telegram_internal_errors_are_transient(self):
        transient = (
            ServerError(request=None, message="internal issue"),
            RpcCallFailError(request=None),
            FloodWaitError(request=None, capture=17),
            ValueError("Request was unsuccessful 6 time(s)"),
        )
        permanent = (
            ValueError("invalid session"),
            ConnectionError("handshake failed"),
            TimeoutError(),
        )
        for error in transient:
            assert _is_transient_telegram_login_error(error)
        for other in permanent:
            assert not _is_transient_telegram_login_error(other)

    async def test_telegram_internal_errors_are_retried(
        self, mock_config_single_token, mocker, caplog
    ):
        session = mocker.patch("vulquantafs.backends.telegram.impl.telethon.Session")
        session.return_value.get.return_value = None
        client = mocker.AsyncMock(spec=TelegramClient)
        client.get_me = mocker.AsyncMock(return_value=mocker.Mock(username="retrybot"))
        client.session = mocker.Mock()
        client.session.save.return_value = "session_string"
        client.start = mocker.AsyncMock(
            side_effect=[
                RpcCallFailError(request=None),
                RpcCallFailError(request=None),
                None,
            ]
        )
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            return_value=client,
        )

        assert await login_as_bots(mock_config_single_token) == [client]

        assert client.start.await_count == 3
        assert "Telegram bot 789 login failed on DC" in caplog.text
        assert "(RpcCallFailError; attempt 1/" in caplog.text

    async def test_each_retry_fails_over_to_a_new_untried_dc(
        self, mock_config_single_token, mocker, caplog
    ):
        session = mocker.patch("vulquantafs.backends.telegram.impl.telethon.Session")
        session.return_value.get.return_value = None
        calls: list = []
        clients = []

        def make_client(*args, **kwargs):
            client = mocker.AsyncMock(spec=TelegramClient)
            client.session = mocker.Mock()
            client.session.save.return_value = "session_string"
            client.session.set_dc.side_effect = lambda *a: calls.append(("set_dc", a))
            client.connect = mocker.AsyncMock(
                side_effect=lambda: calls.append(("connect", None))
            )
            client.disconnect = mocker.AsyncMock()
            client.get_me = mocker.AsyncMock(return_value=mocker.Mock(username="b"))
            client.start = mocker.AsyncMock(side_effect=RpcCallFailError(request=None))
            clients.append(client)
            return client

        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            side_effect=make_client,
        )
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.BOT_LOGIN_RETRY_DELAY", 0
        )

        with pytest.raises(TechnicalError):
            await login_as_bots(mock_config_single_token)

        set_dc_calls = [a for kind, a in calls if kind == "set_dc"]
        assert len(set_dc_calls) == 5
        assert {a for a in set_dc_calls} == {
            (dc_id, ip, port) for dc_id, ip, port in TELEGRAM_DATACENTERS
        }
        # set_dc always precedes the connect of that same attempt
        kinds = [kind for kind, _ in calls]
        assert kinds[0] == "set_dc"
        assert all(c.disconnect.await_count == 1 for c in clients)
        assert "login failed on DC" in caplog.text
        assert any(ip in caplog.text for _, ip, _ in TELEGRAM_DATACENTERS)

    async def test_telethon_giving_up_is_retried_too(
        self, mock_config_single_token, mocker
    ):
        session = mocker.patch("vulquantafs.backends.telegram.impl.telethon.Session")
        session.return_value.get.return_value = None
        client = mocker.AsyncMock(spec=TelegramClient)
        client.get_me = mocker.AsyncMock(return_value=mocker.Mock(username="retrybot"))
        client.session = mocker.Mock()
        client.session.save.return_value = "session_string"
        client.start = mocker.AsyncMock(
            side_effect=[
                ValueError("Request was unsuccessful 6 time(s)"),
                None,
            ]
        )
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            return_value=client,
        )

        assert await login_as_bots(mock_config_single_token) == [client]
        assert client.start.await_count == 2

    async def test_a_persistently_failing_bot_fails_over_to_a_healthy_one(
        self, mock_config, mocker, caplog
    ):
        session = mocker.patch("vulquantafs.backends.telegram.impl.telethon.Session")
        session.return_value.get.return_value = None
        created = []

        def make_client(*args, **kwargs):
            client = mocker.AsyncMock(spec=TelegramClient)
            client.get_me = mocker.AsyncMock(
                return_value=mocker.Mock(username="retrybot")
            )
            client.session = mocker.Mock()
            client.session.save.return_value = "session_string"
            client.start = mocker.AsyncMock(side_effect=starred_start)
            created.append(client)
            return client

        def starred_start(*, bot_token):
            if bot_token == "123:token1":
                raise RpcCallFailError(request=None)

        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            side_effect=make_client,
        )

        result = await login_as_bots(mock_config)

        assert len(result) == 1
        ready_client = result[0]
        assert ready_client in created
        assert any(
            client.start.await_count == 1 for client in created  # type: ignore[attr-defined]
        )
        assert sum(
            client.start.await_count for client in created  # type: ignore[attr-defined]
        ) == (BOT_LOGIN_ATTEMPTS + 1)
        assert "Telegram bot 123 not ready (RpcCallFailError after" in caplog.text

    async def test_a_flood_wait_is_honoured_but_capped(
        self, mock_config_single_token, mocker
    ):
        session = mocker.patch("vulquantafs.backends.telegram.impl.telethon.Session")
        session.return_value.get.return_value = None
        client = mocker.AsyncMock(spec=TelegramClient)
        client.get_me = mocker.AsyncMock(return_value=mocker.Mock(username="retrybot"))
        client.session = mocker.Mock()
        client.session.save.return_value = "session_string"
        client.start = mocker.AsyncMock(
            side_effect=[FloodWaitError(request=None, capture=45), None]
        )
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            return_value=client,
        )
        sleep = mocker.patch("asyncio.sleep", new=AsyncMock())

        assert await login_as_bots(mock_config_single_token) == [client]

        assert client.start.await_count == 2
        awaited = [call.args[0] for call in sleep.await_args_list]
        assert awaited[0] == 0
        assert awaited[1] == FLOOD_WAIT_MAX_SLEEP
        assert awaited[1] < 45


class TestConnectionPool:
    """A session may hold several connections; only bulk calls spread out."""

    @pytest.fixture
    def connections(self, mocker):
        return [mocker.AsyncMock(spec=TelegramClient) for _ in range(3)]

    @pytest.fixture
    def pooled_api(self, connections) -> TelethonAPI:
        return TelethonAPI(connections[0], connections[1:])

    @pytest.mark.asyncio
    async def test_file_parts_are_spread_over_every_connection(
        self, pooled_api, connections
    ):
        for part in range(6):
            await pooled_api.save_file_part(
                SaveFilePartReq(file_id=1, file_part=part, bytes=b"x")
            )

        assert [c.call_count for c in connections] == [2, 2, 2]

    @pytest.mark.asyncio
    async def test_big_file_parts_are_spread_too(self, pooled_api, connections):
        for part in range(3):
            await pooled_api.save_big_file_part(
                SaveBigFilePartReq(
                    file_id=1, file_part=part, bytes=b"x", file_total_parts=3
                )
            )

        assert [c.call_count for c in connections] == [1, 1, 1]

    @pytest.mark.asyncio
    async def test_metadata_calls_stay_on_the_primary_connection(
        self, pooled_api, connections
    ):
        """Only the data path is pooled; the rest keeps one connection."""
        await pooled_api.send_text(SendTextReq(chat=1, text="hello"))
        await pooled_api.send_text(SendTextReq(chat=1, text="again"))

        assert connections[0].send_message.call_count == 2
        assert connections[1].send_message.call_count == 0
        assert connections[2].send_message.call_count == 0

    @pytest.mark.asyncio
    async def test_a_single_connection_is_used_for_everything(self, mocker):
        client = mocker.AsyncMock(spec=TelegramClient)
        api = TelethonAPI(client)

        for part in range(3):
            await api.save_file_part(
                SaveFilePartReq(file_id=1, file_part=part, bytes=b"x")
            )

        assert client.call_count == 3


class TestOpenExtraConnections:
    @pytest.fixture
    def config(self):
        return Config(
            telegram=TelegramConfig(
                api_id=123,
                api_hash="hash",
                account=None,
                bot=BotConfig(token="t", tokens=["t"], session_file="s"),
                private_file_channel=["1"],
                lib="telethon",
                delete_messages_on_remove=False,
                redundancy=None,
            ),
            vulquantafs=Mock(),
        )

    @staticmethod
    def _pool_size(mocker, size: int):
        cfg = Mock()
        cfg.vulquantafs.transfer = TransferConfig.from_dict(
            {"connection_pool_size": size}
        )
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.get_config", return_value=cfg
        )

    @pytest.mark.asyncio
    async def test_a_pool_of_one_opens_nothing(self, mocker, config):
        self._pool_size(mocker, 1)
        client = mocker.AsyncMock(spec=TelegramClient)

        assert await open_extra_connections(config, client) == []

    @pytest.mark.asyncio
    async def test_the_remaining_connections_are_opened(self, mocker, config):
        self._pool_size(mocker, 4)
        client = mocker.MagicMock()
        client.session.save.return_value = "session-string"
        mocker.patch("vulquantafs.backends.telegram.impl.telethon.StringSession")
        built = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            side_effect=lambda *_a, **_kw: mocker.AsyncMock(spec=TelegramClient),
        )

        extra = await open_extra_connections(config, client)

        # Three more on top of the one the caller already holds
        assert len(extra) == 3
        assert built.call_count == 3
        assert all(
            call.kwargs["receive_updates"] is False for call in built.call_args_list
        )
        for connection in extra:
            connection.connect.assert_awaited_once()  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_a_connection_that_fails_is_not_fatal(self, mocker, config):
        """Fewer connections is a slower transfer, not a broken one."""
        self._pool_size(mocker, 4)
        client = mocker.MagicMock()
        client.session.save.return_value = "session-string"
        mocker.patch("vulquantafs.backends.telegram.impl.telethon.StringSession")

        opened: list = []

        def build(*_args, **_kwargs):
            connection = mocker.AsyncMock(spec=TelegramClient)
            connection.disconnect = mocker.AsyncMock()
            if len(opened) == 1:
                connection.connect.side_effect = OSError("no route to host")
            opened.append(connection)
            return connection

        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            side_effect=build,
        )

        extra = await open_extra_connections(config, client)

        assert len(extra) == 1

    async def test_hanging_optional_connection_does_not_block_startup(
        self, mocker, config
    ):
        self._pool_size(mocker, 4)
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.EXTRA_CONNECTION_WARMUP_SECONDS",
            0.05,
        )
        client = mocker.MagicMock()
        client.session.save.return_value = "session-string"
        mocker.patch("vulquantafs.backends.telegram.impl.telethon.StringSession")
        ready, blocked = [mocker.AsyncMock(spec=TelegramClient) for _ in range(2)]

        async def stall():
            await asyncio.Future()

        blocked.connect.side_effect = stall
        blocked.disconnect = mocker.AsyncMock()
        built = mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon._RPCOnlyTelegramClient",
            side_effect=[ready, blocked],
        )

        async with asyncio.timeout(1):
            assert await open_extra_connections(config, client) == [ready]

        blocked.disconnect.assert_awaited_once()
        assert built.call_count == 2


@pytest.mark.asyncio
async def test_rpc_only_connection_skips_updates_but_receives_rpc_replies(mocker):
    from vulquantafs.backends.telegram.impl.telethon import _RPCOnlyTelegramClient

    # Telethon 1.40 starts its own difference loop even with receive_updates
    # disabled. The storage transport must not enter it on any connection.
    pump = mocker.patch.object(TelegramClient, "_update_loop", new_callable=AsyncMock)
    client = _RPCOnlyTelegramClient(
        StringSession(), 12345, "test", receive_updates=False
    )
    await client._update_loop()
    pump.assert_not_awaited()

    reply = asyncio.get_running_loop().create_future()
    reply.set_result(True)
    send = mocker.patch.object(client._sender, "send", return_value=reply)
    req = tlf.upload.SaveFilePartRequest(file_id=1, file_part=0, bytes=b"test")
    assert await client(req) is True
    wrapped = send.call_args.args[0]
    assert isinstance(wrapped, tlf.InvokeWithoutUpdatesRequest)
    assert wrapped.query is req


class TestChunkCacheInvalidation:
    """Cached bytes must not outlive the message they came from."""

    @pytest.fixture
    def cache(self, mocker):
        cache = ChunkCache(1024 * 1024)
        mocker.patch(
            "vulquantafs.backends.telegram.impl.telethon.chunk_cache",
            return_value=cache,
        )
        return cache

    @pytest.fixture
    def api(self, mocker) -> TelethonAPI:
        return TelethonAPI(mocker.AsyncMock(spec=TelegramClient))

    @pytest.mark.asyncio
    async def test_editing_a_message_drops_its_blocks(self, api, cache):
        cache.put((5, 99, 0), b"stale")
        cache.put((5, 100, 0), b"kept")

        await api.edit_message_text(
            EditMessageTextReq(chat=5, message_id=99, text="new")
        )

        assert not cache.contains((5, 99, 0))
        assert cache.contains((5, 100, 0))

    @pytest.mark.asyncio
    async def test_replacing_the_document_drops_its_blocks(self, api, cache):
        cache.put((5, 99, 0), b"stale")

        await api.edit_message_media(
            EditMessageMediaReq(
                chat=5,
                message_id=99,
                file=UploadedFile(id=1, parts=1, name="f"),
            )
        )

        assert not cache.contains((5, 99, 0))

    @pytest.mark.asyncio
    async def test_deleting_messages_drops_their_blocks(self, api, cache):
        cache.put((5, 1, 0), b"a")
        cache.put((5, 2, 0), b"b")
        cache.put((5, 3, 0), b"c")

        await api.delete_messages(DeleteMessagesReq(chat=5, message_ids=(1, 2)))

        assert not cache.contains((5, 1, 0))
        assert not cache.contains((5, 2, 0))
        assert cache.contains((5, 3, 0))


class TestRpcTimeout:
    """A down Telegram network never answers and never raises.

    The library re-connects forever, so every call into a network that
    only drops the packets just hangs -- an outage has to become a
    ``TechnicalError`` within the configured bound, or the write
    failover of a mirror group never gets a chance to break in.
    """

    @staticmethod
    def _timeout(mocker, seconds: int):
        cfg = Mock()
        cfg.vulquantafs.transfer = TransferConfig.from_dict({"rpc_timeout_s": seconds})
        mocker.patch(
            "vulquantafs.backends.telegram.interface.get_config", return_value=cfg
        )

    @staticmethod
    def _hanging(mocker) -> AsyncMock:
        async def hang(*args, **kwargs):
            await asyncio.sleep(60)

        return mocker.AsyncMock(side_effect=hang)

    @pytest.mark.asyncio
    async def test_a_silent_client_becomes_a_technical_error(self, mocker):
        self._timeout(mocker, 1)
        client = mocker.AsyncMock(spec=TelegramClient)
        client.send_message = self._hanging(mocker)
        api = TelethonAPI(client)

        start = time.monotonic()
        with pytest.raises(TechnicalError):
            await api.send_text(SendTextReq(chat=5, text="hello"))
        assert time.monotonic() - start < 30

    @pytest.mark.asyncio
    async def test_a_hanging_file_part_upload_is_bounded_too(self, mocker):
        self._timeout(mocker, 1)
        # ``save_big_file_part`` calls the client itself: the transfer
        # connection is the call.
        client = mocker.AsyncMock(spec=TelegramClient)

        async def hang(req):
            await asyncio.sleep(60)

        client.side_effect = hang
        api = TelethonAPI(client)

        req = SaveBigFilePartReq(file_id=1, file_part=0, bytes=b"x", file_total_parts=1)
        with pytest.raises(TechnicalError):
            await api.save_big_file_part(req)

    @pytest.mark.asyncio
    async def test_a_zero_timeout_disables_the_bound(self, mocker):
        self._timeout(mocker, 0)
        client = mocker.AsyncMock(spec=TelegramClient)

        async def slow_but_alive(*args, **kwargs):
            await asyncio.sleep(0.2)
            sent = Mock()
            sent.id = 7
            return sent

        client.send_message = mocker.AsyncMock(side_effect=slow_but_alive)
        api = TelethonAPI(client)

        assert (await api.send_text(SendTextReq(chat=5, text="hello"))).message_id == 7
