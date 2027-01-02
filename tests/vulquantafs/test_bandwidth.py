import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import aiohttp
import discord
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from telethon import TelegramClient

from vulquantafs import bandwidth
from vulquantafs.backends.discord.client import DiscordBotAPI, _gate_requests
from vulquantafs.backends.discord.store import MAX_TEXT_CHARS, DiscordStore
from vulquantafs.backends.telegram.impl.telethon import TelethonAPI
from vulquantafs.backends.telegram.interface import ITDLibClient
from vulquantafs.backends.telegram.uploader import FileUploader, WorkersConfig
from vulquantafs.bandwidth import BandwidthConfig, Limit, Limiter
from vulquantafs.config import TransferConfig
from vulquantafs.core import tee
from vulquantafs.errors import RpcTimeoutError
from vulquantafs.reqres import (
    DownloadFileReq,
    FileMessageFromBuffer,
    FileMessageFromStream,
    SaveFilePartResp,
)
from vulquantafs.utils import priority
from vulquantafs.utils.prefetching_chain import prefetching_chain

MB = 1_000_000


@pytest.fixture(autouse=True)
def no_limits():
    yield
    bandwidth.UPLOAD.set_mbps(None)
    bandwidth.DOWNLOAD.set_mbps(None)


class TestConfig:
    def test_nothing_given_limits_nothing_and_tests_at_the_start(self):
        config = BandwidthConfig.from_dict(None)
        assert config.upload_limit is None and config.download_limit is None
        assert config.speedtest.enabled
        assert config.speedtest.interval_hours == 12

    @pytest.mark.parametrize(
        "value, expected",
        [
            (20, Limit(mbps=20)),
            (2.5, Limit(mbps=2.5)),
            ("20", Limit(mbps=20)),
            ("20 Mbps", Limit(mbps=20)),
            ("20mbps", Limit(mbps=20)),
            ("80%", Limit(percent=80)),
            ("12.5 %", Limit(percent=12.5)),
            (None, None),
            (0, None),
            ("0 Mbps", None),
        ],
    )
    def test_a_limit_is_a_speed_or_a_share(self, value, expected):
        assert Limit.parse(value, "x") == expected

    @pytest.mark.parametrize(
        "value",
        ["fast", "", "0%", "101%", "-5", "0.5 Mbps", True, [], "20 MB/s", "1e9", "²"],
    )
    def test_anything_else_is_refused_by_name(self, value):
        with pytest.raises(ValueError, match="bandwidth.upload_limit"):
            BandwidthConfig.from_dict({"upload_limit": value})

    @pytest.mark.parametrize("hours", [-1, 0.1, True, "6", float("nan"), 99999])
    def test_an_impossible_interval_is_refused(self, hours):
        with pytest.raises(ValueError, match="interval_hours"):
            BandwidthConfig.from_dict({"speedtest": {"interval_hours": hours}})

    @pytest.mark.parametrize(
        "data",
        [{"uplaod_limit": 5}, {"speedtest": {"every": 1}}, [1], {"speedtest": 3}],
    )
    def test_a_typing_mistake_is_not_ignored(self, data):
        with pytest.raises(ValueError, match="bandwidth"):
            BandwidthConfig.from_dict(data)

    def test_percent_needs_the_speed_test(self):
        with pytest.raises(ValueError, match="needs the speed test"):
            BandwidthConfig.from_dict(
                {"upload_limit": "80%", "speedtest": {"enabled": False}}
            )

    def test_percent_of_a_measurement(self):
        assert Limit(percent=80).resolve(50) == 40
        assert Limit(percent=80).resolve(None) is None
        assert Limit(mbps=7).resolve(None) == 7
        # A hopeless measurement must not bring everything to a halt.
        assert Limit(percent=10).resolve(0.2) == bandwidth.MIN_MBPS


class TestLimiter:
    async def test_without_a_limit_nothing_waits_but_everything_counts(self):
        limiter = Limiter()
        for _ in range(100):
            await asyncio.wait_for(limiter.take(MB), 1)
        assert limiter.total == 100 * MB
        assert not limiter.saturated()

    async def test_the_sum_of_all_transfers_stays_under_the_limit(self):
        limiter = Limiter()
        limiter.set_mbps(80)  # 10 MB/s

        async def transfer():
            for _ in range(10):
                await limiter.take(100_000)

        started = time.monotonic()
        await asyncio.gather(*(transfer() for _ in range(5)))
        took = time.monotonic() - started
        # 5 MB take half a second; the last turn is given before it is paid.
        assert 0.4 <= took < 1.0
        assert limiter.saturated()

    async def test_a_part_larger_than_the_burst_gets_its_turn(self):
        limiter = Limiter()
        limiter.set_mbps(80)
        await asyncio.wait_for(limiter.take(MB), 1)
        started = time.monotonic()
        await asyncio.wait_for(limiter.take(1), 1)
        assert time.monotonic() - started >= 0.08

    async def test_lifting_the_limit_frees_everybody(self):
        limiter = Limiter()
        limiter.set_mbps(1)
        await limiter.take(10 * MB)
        waiting = [asyncio.create_task(limiter.take(MB)) for _ in range(3)]
        await asyncio.sleep(0.01)
        assert not any(t.done() for t in waiting)
        limiter.set_mbps(None)
        await asyncio.wait_for(asyncio.gather(*waiting), 1)

    async def test_clients_go_first_and_copies_are_not_starved(self):
        limiter = Limiter()
        limiter.set_mbps(80)
        await limiter.take(500_000)
        order = []

        async def take(name):
            await limiter.take(10_000)
            order.append(name)

        with priority.background():
            tasks = [asyncio.create_task(take("copy")) for _ in range(10)]
        await asyncio.sleep(0)
        tasks += [asyncio.create_task(take("client")) for _ in range(10)]
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        first = order[:10]
        assert first.count("client") == 8 and first.count("copy") == 2

    async def test_a_cancelled_waiter_costs_the_others_nothing(self):
        limiter = Limiter()
        limiter.set_mbps(80)
        await limiter.take(MB)
        gone = asyncio.create_task(limiter.take(100 * MB))
        await asyncio.sleep(0)
        stays = asyncio.create_task(limiter.take(1))
        await asyncio.sleep(0)
        gone.cancel()
        await asyncio.wait_for(stays, 1)

    async def test_an_upload_counts_when_it_may_leave(self):
        limiter = Limiter()
        limiter.set_mbps(1)
        await limiter.take(MB)
        gone = asyncio.create_task(limiter.take(MB))
        await asyncio.sleep(0.01)
        assert limiter.total == MB
        gone.cancel()
        await asyncio.gather(gone, return_exceptions=True)
        assert limiter.total == MB

    async def test_a_download_counts_when_it_is_here(self):
        limiter = Limiter(received=True)
        limiter.set_mbps(1)
        await limiter.take(MB)
        gone = asyncio.create_task(limiter.take(MB))
        await asyncio.sleep(0.01)
        assert limiter.total == 2 * MB
        gone.cancel()

    async def test_metadata_does_not_wait_but_counts(self):
        limiter = Limiter()
        limiter.set_mbps(1)
        await limiter.take(10 * MB)

        @bandwidth.unmetered
        async def metadata():
            await asyncio.gather(*(limiter.take(5) for _ in range(3)))

        await asyncio.wait_for(metadata(), 0.5)
        assert limiter.total == 10 * MB + 15
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(limiter.take(5), 0.05)


class TestDeadline:
    async def test_waiting_for_the_limit_does_not_use_up_the_time(self):
        bandwidth.UPLOAD.set_mbps(80)
        await bandwidth.UPLOAD.take(3 * MB)  # 0.3 s ahead
        async with bandwidth.timeout(0.1):
            await bandwidth.UPLOAD.take(1)

    async def test_also_in_a_task_of_its_own(self):
        """aiohttp sends a request body in a task it creates."""
        bandwidth.UPLOAD.set_mbps(80)
        await bandwidth.UPLOAD.take(3 * MB)
        async with bandwidth.timeout(0.1):
            await asyncio.gather(
                asyncio.create_task(bandwidth.UPLOAD.take(1)),
                asyncio.create_task(bandwidth.UPLOAD.take(1)),
            )

    async def test_silence_still_ends_it(self):
        bandwidth.UPLOAD.set_mbps(80)
        await bandwidth.UPLOAD.take(MB)
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            async with bandwidth.timeout(0.1):
                await bandwidth.UPLOAD.take(1)
                await asyncio.sleep(5)
        assert time.monotonic() - started < 1

    @staticmethod
    async def _read(chunks, deadline):
        """Like a part of a file: a new deadline for every chunk."""
        got = 0
        while True:
            async with bandwidth.timeout(deadline):
                chunk = await anext(chunks, None)
            if chunk is None:
                return got
            got += len(chunk)

    async def test_reading_ahead_stops_the_clock_of_every_next_chunk(self):
        """The tasks that read ahead outlive the deadline they started under."""
        size = 512 * 1024
        bandwidth.DOWNLOAD.set_mbps(80)

        async def piece():
            for _ in range(4):
                await bandwidth.DOWNLOAD.take(size)
                yield b"x" * size

        # Nested as in the server: the parts of a file, and the pieces of one.
        inner = [prefetching_chain([piece(), piece()]) for _ in range(2)]
        chunks = prefetching_chain(inner)
        assert await self._read(chunks, 0.12) == 16 * size

    async def test_a_silent_source_read_ahead_still_ends_it(self):
        bandwidth.DOWNLOAD.set_mbps(80)
        await bandwidth.DOWNLOAD.take(MB)

        async def piece():
            await bandwidth.DOWNLOAD.take(1)
            yield b"x"
            await asyncio.sleep(5)
            yield b"y"

        chunks = prefetching_chain([piece()])
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await self._read(chunks, 0.1)
        assert time.monotonic() - started < 1

    async def test_no_deadline(self):
        async with bandwidth.timeout(None):
            await asyncio.sleep(0)


async def test_an_attachment_goes_out_at_the_limit_and_complete():
    got = {}

    async def receive(request):
        form = await request.post()
        got["data"], got["name"] = form["f"].file.read(), form["f"].filename
        return web.Response()

    app = web.Application(client_max_size=10 * MB)
    app.router.add_post("/", receive)
    data = bytes(range(256)) * 8000  # 2 MB
    bandwidth.UPLOAD.set_mbps(40)  # 5 MB/s

    form = aiohttp.FormData()
    form.add_field("f", bandwidth.MeteredBytes(data), filename="a.bin")
    started = time.monotonic()
    async with Server(app) as server, aiohttp.ClientSession() as session:
        async with session.post(server.make_url("/"), data=form) as response:
            assert response.status == 200
    assert got == {"data": data, "name": "a.bin"}
    assert 0.3 <= time.monotonic() - started < 2


class TestStores:
    """The places where file contents really cross the line."""

    PART = 512 * 1024

    async def test_telegram_parts_wait_before_their_time_starts(self, mocker):
        config = mocker.Mock()
        config.vulquantafs.transfer = TransferConfig.from_dict(
            {"upload_part_timeout_s": 1}
        )
        for module in ("uploader", "interface"):
            mocker.patch(
                f"vulquantafs.backends.telegram.{module}.get_config",
                return_value=config,
            )
        sent = []

        async def save(req):
            sent.append(len(req.bytes))
            return SaveFilePartResp(success=True)

        client = mocker.AsyncMock(spec=ITDLibClient)
        client.save_big_file_part = save

        async def source():
            for _ in range(6):
                yield b"x" * self.PART

        # Six parts take 1.5 s, longer than one part may take to be answered.
        bandwidth.UPLOAD.set_mbps(6 * self.PART * 8 / 1.5 / MB)
        started = time.monotonic()
        uploader = FileUploader(
            client, FileMessageFromStream.new(stream=source(), size=-1)
        )
        assert await uploader.upload() == 6 * self.PART
        assert time.monotonic() - started >= 1.0
        assert sum(sent) == 6 * self.PART

    @staticmethod
    def _small_upload(mocker, save, parts):
        config = mocker.Mock()
        config.vulquantafs.transfer = TransferConfig.from_dict(
            {"upload_part_timeout_s": 1}
        )
        for module in ("uploader", "interface"):
            mocker.patch(
                f"vulquantafs.backends.telegram.{module}.get_config",
                return_value=config,
            )
        mocker.patch("vulquantafs.backends.telegram.uploader.RETRY_BASE_DELAY", 0.01)
        client = mocker.AsyncMock(spec=ITDLibClient)
        client.save_file_part = save
        return FileUploader(
            client,
            FileMessageFromBuffer.new(
                buffer=b"x" * (parts * TestStores.PART), name="a"
            ),
            workers=WorkersConfig(small=3, big=3),
        )

    async def test_a_lost_part_survives_the_queue_of_other_uploads(self, mocker):
        sent: list = []
        others: list = []

        async def save(req):
            sent.append(req.file_part)
            if req.file_part == 1 and sent.count(1) == 1:
                # Its answer is lost, and other files queue up for 2.4 seconds.
                others.extend(
                    asyncio.create_task(bandwidth.UPLOAD.take(self.PART))
                    for _ in range(8)
                )
                await asyncio.sleep(0)
                await asyncio.sleep(60)
            return SaveFilePartResp(success=True)

        bandwidth.UPLOAD.set_mbps(self.PART * 8 / 0.3 / MB)  # a part in 0.3 s
        uploader = self._small_upload(mocker, save, parts=3)
        assert await asyncio.wait_for(uploader.upload(), 20) == 3 * self.PART
        assert sorted(sent) == [0, 1, 1, 2]
        await asyncio.gather(*others)

    async def test_a_store_that_falls_silent_is_still_given_up(self, mocker):
        answered: list = []

        async def save(req):
            if answered:
                await asyncio.sleep(60)
            answered.append(req.file_part)
            return SaveFilePartResp(success=True)

        bandwidth.UPLOAD.set_mbps(self.PART * 8 / 0.1 / MB)
        uploader = self._small_upload(mocker, save, parts=6)
        started = time.monotonic()
        with pytest.raises(RpcTimeoutError):
            await uploader.upload()
        assert time.monotonic() - started < 5

    async def test_telegram_downloads_count(self, mocker):
        api = TelethonAPI(mocker.AsyncMock(spec=TelegramClient))
        document = mocker.Mock(id=1, access_hash=2, file_reference=b"")
        mocker.patch.object(api, "_document_for", return_value=document)

        async def iter_download(**kwargs):
            for _ in range(4):
                yield b"x" * 500_000

        mocker.patch.object(api._client, "iter_download", iter_download)
        bandwidth.DOWNLOAD.set_mbps(40)
        started = time.monotonic()
        response = await api.download_file(
            DownloadFileReq(chat=1, message_id=1, begin=0, end=2 * MB - 1)
        )
        got = [len(chunk) async for chunk in response.chunks]
        assert sum(got) == 2 * MB
        assert time.monotonic() - started >= 0.25

    async def test_discord_downloads_count(self, mocker):
        message = mocker.Mock(attachments=[mocker.Mock(size=2 * MB, url="u")])

        async def iter_chunked(_):
            for _ in range(4):
                yield b"x" * 500_000

        api = DiscordBotAPI(mocker.Mock())
        mocker.patch.object(api, "_fetch", return_value=message)
        session = mocker.Mock()
        session.get = mocker.AsyncMock(
            return_value=mocker.Mock(
                status=200, content=mocker.Mock(iter_chunked=iter_chunked)
            )
        )
        mocker.patch.object(api, "_session", return_value=session)
        bandwidth.DOWNLOAD.set_mbps(40)
        started = time.monotonic()
        chunks, size = await api.download(1, 1, 0, -1)
        assert sum([len(c) async for c in chunks]) == size == 2 * MB
        assert time.monotonic() - started >= 0.25

    @pytest.mark.parametrize("limit, longer", [(None, False), (5, True)])
    async def test_a_limited_attachment_may_take_longer_than_five_minutes(
        self, limit, longer
    ):
        seen = []

        async def request(route, **kwargs):
            seen.append(kwargs)

        bot = SimpleNamespace(http=SimpleNamespace(request=request))
        _gate_requests(cast(Any, bot))
        route = SimpleNamespace(method="POST", path="/channels/1/messages")
        bandwidth.UPLOAD.set_mbps(limit)
        await bot.http.request(route, files=["f"])
        await bot.http.request(route)
        # Metadata is not limited, so an unanswered write of it ends as usual.
        await bandwidth.unmetered(bot.http.request)(route, files=["f"])
        assert ("timeout" in seen[0]) is longer
        assert "timeout" not in seen[1] and "timeout" not in seen[2]

    async def test_discord_metadata_without_an_answer_is_sent_again(self, monkeypatch):
        """The real library and a server that takes an attachment and is silent."""
        attempts: list = []

        def reply(data):
            # The library compares the content type literally.
            return web.Response(
                body=json.dumps(data).encode(), content_type="application/json"
            )

        def message(mid):
            user = {"id": "1", "username": "b", "discriminator": "0", "avatar": None}
            return reply(
                {
                    "id": str(mid),
                    "channel_id": "5",
                    "author": user,
                    "content": "",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                    "edited_timestamp": None,
                    "tts": False,
                    "mention_everyone": False,
                    "mentions": [],
                    "mention_roles": [],
                    "attachments": [],
                    "embeds": [],
                    "pinned": False,
                    "type": 0,
                }
            )

        async def answer(request):
            if request.method == "GET":
                if request.path.endswith("@me"):
                    return reply({"id": "1", "username": "b"})
                return message(7)
            await request.read()
            attempts.append(request.method)
            if attempts.count(request.method) == 1:
                await asyncio.sleep(2)
            return message(7)

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", answer)
        # The library leaves the time to aiohttp: five minutes in all.
        monkeypatch.setattr(
            aiohttp.client, "DEFAULT_TIMEOUT", aiohttp.ClientTimeout(total=0.3)
        )
        bot = discord.Client(intents=discord.Intents.none())
        _gate_requests(bot)
        api = DiscordBotAPI(bot)
        monkeypatch.setattr(
            api, "_channel", AsyncMock(return_value=bot.get_partial_messageable(5))
        )
        store = DiscordStore([api], 5, retry_interval=0.01)
        bandwidth.UPLOAD.set_mbps(1)
        async with Server(app) as server:
            monkeypatch.setattr(discord.http.Route, "BASE", str(server.make_url("")))
            await bot.http.static_login("token")
            try:
                async with asyncio.timeout(5):
                    assert await store.send_text("x" * (MAX_TEXT_CHARS + 1)) == 7
                    assert await store.replace_document(7, b"{}", "m.json") == 7
            finally:
                await bot.http.close()
        assert attempts == ["POST", "POST", "PATCH", "PATCH"]

    async def test_a_store_is_not_called_slow_for_waiting_its_turn(self, monkeypatch):
        monkeypatch.setattr(tee, "STALL_LIMIT_S", 0.1)
        monkeypatch.setattr(tee, "STALL_CHECK_S", 0.01)
        bandwidth.UPLOAD.set_mbps(80)
        await bandwidth.UPLOAD.take(4 * MB)  # everybody waits 0.4 s
        dropped: list = []

        def give_up(branch):
            dropped.append(branch)
            return True

        branch = tee.TeeBranch("dc", 10)

        async def store():
            await bandwidth.UPLOAD.take(1)
            async for _ in branch.stream():
                pass

        reading = asyncio.create_task(store())
        await asyncio.sleep(0)
        for _ in range(3):
            await branch.feed(b"x" * 10, give_up)
        await branch.finish()
        await reading
        assert not dropped
