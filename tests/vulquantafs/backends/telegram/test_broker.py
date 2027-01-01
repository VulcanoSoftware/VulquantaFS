import asyncio
from typing import List, Optional, Sequence, cast
from unittest.mock import Mock

import pytest

from vulquantafs.backends.telegram import broker as mb
from vulquantafs.backends.telegram.broker import MessageBroker
from vulquantafs.reqres import GetMessagesResp, MessageResp
from vulquantafs.backends.telegram.interface import ITDLibClient, TDLibApi
from vulquantafs.utils.message_cache import channel_cache, global_message_cache


def _message(message_id: int) -> MessageResp:
    return MessageResp(message_id=message_id, text="", document=None)


def _ids(messages: Sequence[Optional[MessageResp]]) -> List[int]:
    assert all(m is not None for m in messages)
    return [m.message_id for m in messages if m is not None]


class FakeBot:
    """Records every batch it is asked for, so coalescing stays observable.

    Fills the channel cache on the way out, the way the real Telegram
    implementations do -- that is what lets the broker's cache
    short-circuit be exercised.
    """

    def __init__(
        self,
        name: str = "bot",
        fail: Optional[Exception] = None,
        reject: Sequence[int] = (),
    ):
        self.name = name
        self.fail = fail
        # Ids this bot refuses, the way Telegram rejects an id it cannot
        # address; the rest of a batch is fine on its own.
        self.reject = set(reject)
        self.batches: List[tuple] = []

    async def get_messages(self, req) -> GetMessagesResp:
        self.batches.append(tuple(sorted(req.message_ids)))
        if self.fail:
            raise self.fail
        if self.reject.intersection(req.message_ids):
            raise RuntimeError("id rejected")
        messages = [_message(mid) for mid in req.message_ids]
        cache = channel_cache(req.chat).id
        for message in messages:
            cache[message.message_id] = message
        return GetMessagesResp(messages)

    async def get_me(self):
        return Mock(name_=self.name, name=self.name)


@pytest.fixture(autouse=True)
def fast_delay(mocker):
    mocker.patch.object(mb, "DELAY", 0.02)


@pytest.fixture(autouse=True)
def clean_cache():
    global_message_cache.clear()
    yield
    global_message_cache.clear()


def _broker(*bots: FakeBot, channel: int = 4242) -> MessageBroker:
    return MessageBroker(TDLibApi(bots=cast(List[ITDLibClient], list(bots))), channel)


class TestBatching:
    @pytest.mark.asyncio
    async def test_requests_in_one_window_share_a_single_call(self):
        bot = FakeBot()
        broker = _broker(bot)

        results = await asyncio.gather(
            broker.get_messages([1, 2]), broker.get_messages([2, 3])
        )

        assert len(bot.batches) == 1
        assert bot.batches[0] == (1, 2, 3)
        assert _ids(results[0]) == [1, 2]
        assert _ids(results[1]) == [2, 3]

    @pytest.mark.asyncio
    async def test_a_steady_request_stream_does_not_postpone_the_flush(self):
        """The window runs from the first pending request, not the last.

        Restarting the timer on every arrival is what used to let a busy
        client starve the request that had been waiting longest.
        """
        bot = FakeBot()
        broker = _broker(bot)

        first = asyncio.ensure_future(broker.get_messages([1]))
        noise: List[asyncio.Future] = []

        async def keep_asking() -> None:
            for message_id in range(2, 20):
                await asyncio.sleep(mb.DELAY / 4)
                noise.append(asyncio.ensure_future(broker.get_messages([message_id])))

        asking = asyncio.ensure_future(keep_asking())
        try:
            result = await asyncio.wait_for(first, timeout=mb.DELAY * 10)
        finally:
            asking.cancel()
            await asyncio.gather(asking, *noise, return_exceptions=True)

        assert _ids(result) == [1]

    @pytest.mark.asyncio
    async def test_a_later_request_starts_a_new_window(self):
        bot = FakeBot()
        broker = _broker(bot)

        await broker.get_messages([1])
        await broker.get_messages([2])

        assert bot.batches == [(1,), (2,)]

    @pytest.mark.asyncio
    async def test_cached_messages_skip_the_broker(self):
        bot = FakeBot()
        broker = _broker(bot)

        await broker.get_messages([1])
        await broker.get_messages([1])

        assert len(bot.batches) == 1


class TestFailover:
    @pytest.mark.asyncio
    async def test_a_failing_bot_is_retried_on_the_next_one(self):
        failing = FakeBot("failing", fail=RuntimeError("boom"))
        healthy = FakeBot("healthy")
        broker = _broker(failing, healthy)

        result = await broker.get_messages([7])

        assert _ids(result) == [7]
        assert healthy.batches == [(7,)]

    @pytest.mark.asyncio
    async def test_a_single_bot_deployment_still_attempts_the_request(self):
        """A lone bot must be tried once.

        The retry width used to come from ``bot.tokens`` in the config,
        which is empty for deployments still on the legacy ``bot.token``
        key -- the loop then never ran and every request failed silently.
        """
        only = FakeBot("only")
        broker = _broker(only)

        result = await broker.get_messages([9])

        assert _ids(result) == [9]
        assert only.batches == [(9,)]

    @pytest.mark.asyncio
    async def test_all_bots_failing_propagates_to_the_caller(self):
        broker = _broker(
            FakeBot("a", fail=RuntimeError("boom")),
            FakeBot("b", fail=RuntimeError("boom")),
        )

        with pytest.raises(RuntimeError, match="boom"):
            await broker.get_messages([1])


class WedgedBot(FakeBot):
    """A bot that answers only after its first batch was abandoned.

    The state a packet-dropping outage leaves behind: the connection is
    half-open, the request is sent and never answered, and the client
    still claims to be connected. Only the attempt bound of the broker
    gets the collector past it.
    """

    def __init__(self, name: str = "wedged", silent: int = 1):
        super().__init__(name)
        self.attempts = 0
        self.silent = silent

    async def get_messages(self, req) -> GetMessagesResp:
        self.attempts += 1
        if self.attempts <= self.silent:
            await asyncio.Event().wait()
        return await super().get_messages(req)


class _FreshFailure(FakeBot):
    """Raises a new error each time, as a real client does (a shared
    instance gets its traceback replaced and hides the cycle)."""

    async def get_messages(self, req) -> GetMessagesResp:
        self.batches.append(tuple(sorted(req.message_ids)))
        raise RuntimeError("down")


class TestNoCycleAfterFailure:
    """A kept bot error holds the batch's frame through its traceback: it
    must be dropped once another bot answers, and after the last one
    fails, or the pair waits for a full garbage collection."""

    @pytest.mark.asyncio
    async def test_after_the_next_bot_answers(self):
        from tests.fakes.cycles import cyclic_frames

        broker = _broker(_FreshFailure("a"), FakeBot("b"))
        with cyclic_frames("backends/telegram/broker.py") as cycles:
            await broker.get_messages([7])
            await asyncio.sleep(0.1)
        assert cycles == []

    @pytest.mark.asyncio
    async def test_after_every_bot_failed(self):
        from tests.fakes.cycles import cyclic_frames

        broker = _broker(
            _FreshFailure("a"),
            _FreshFailure("b"),
        )
        with cyclic_frames("backends/telegram/broker.py") as cycles:
            try:
                await broker.get_messages([8])
            except Exception:
                pass
            await asyncio.sleep(0.1)
        assert cycles == []


class TestSilentSender:
    """A silent sender must hold the single collector task no longer

    than its attempt bound. The callers bound their own wait at 3 s and
    fail over to the mirrors, but their cancelling only abandons the
    answer -- the request kept running in the collector, which is the
    one task every queued request shares. A sender wedged after an
    outage then held *every* download's probes stuck for as long as the
    silence lasted, even after the store had recovered: no batch was
    ever sent again, so nothing ever noticed the network was back.
    """

    @pytest.mark.asyncio
    async def test_a_silent_attempt_is_abandoned_and_the_next_bot_serves(self, mocker):
        mocker.patch.object(mb, "ATTEMPT_TIMEOUT_S", 0.2)
        wedged = WedgedBot()
        healthy = FakeBot("healthy")
        broker = _broker(wedged, healthy)

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(broker.get_messages([11]), 0.05)

        answer = await broker.get_messages([12])

        assert _ids(answer) == [12]
        assert wedged.attempts >= 1
        assert healthy.batches

    @pytest.mark.asyncio
    async def test_a_collector_behind_an_always_silent_bot_fails_its_batch(
        self, mocker
    ):
        mocker.patch.object(mb, "ATTEMPT_TIMEOUT_S", 0.2)
        wedged = WedgedBot(silent=10)
        broker = _broker(wedged)

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(broker.get_messages([11]), 0.05)

        with pytest.raises(asyncio.TimeoutError):
            await broker.get_messages([12])


class TestPoisonedBatch:
    """One unusable id must not cost the other requests in the window.

    A descriptor can name a 19-digit Discord snowflake while it is fed to
    the Telegram channel (written when the other store was the primary).
    MTProto cannot encode that id at all, so the request used to fail
    before it left, and every file whose descriptor shared the batch was
    served as an empty file although its parts were in the channel.
    """

    @pytest.mark.asyncio
    async def test_a_foreign_id_is_answered_missing_and_never_sent(self):
        bot = FakeBot()
        broker = _broker(bot)

        result = await broker.get_messages([1, 1574871427142914142])

        assert bot.batches == [(1,)]
        assert result[0] is not None and result[0].message_id == 1
        assert result[1] is None

    @pytest.mark.asyncio
    async def test_a_rejected_id_does_not_fail_the_other_requests(self):
        bot = FakeBot(reject=[42])
        broker = _broker(bot)

        good, bad = await asyncio.gather(
            broker.get_messages([1, 2]),
            broker.get_messages([42]),
            return_exceptions=True,
        )

        assert not isinstance(good, BaseException)
        assert _ids(good) == [1, 2]
        assert isinstance(bad, RuntimeError)

    @pytest.mark.asyncio
    async def test_a_request_sharing_a_rejected_id_keeps_its_other_ids(self):
        bot = FakeBot(reject=[42])
        broker = _broker(bot)

        result = await broker.get_messages([7, 42])

        assert result[0] is not None and result[0].message_id == 7
        assert result[1] is None


class TestUnreachable:
    """During an outage the message cache still answers for some ids. The
    others are unanswered, not gone: reported as missing, a 10 GB file was
    declared lost for as long as Telegram was away."""

    @pytest.mark.asyncio
    async def test_a_partly_cached_request_fails_as_a_whole(self):
        channel_cache(4242).id[1] = _message(1)

        class Offline(FakeBot):
            """Like the real client: ids in the cache need no network."""

            async def get_messages(self, req) -> GetMessagesResp:
                if set(req.message_ids) <= {1}:
                    return await super().get_messages(req)
                raise TimeoutError("silent")

        broker = _broker(Offline())
        with pytest.raises(TimeoutError):
            await broker.get_messages([1, 2])

    @pytest.mark.asyncio
    async def test_a_refused_id_is_still_reported_missing(self):
        broker = _broker(FakeBot(reject=[2]))
        found = await broker.get_messages([1, 2])
        assert found[0] is not None and found[1] is None

    @pytest.mark.asyncio
    async def test_an_unreachable_store_is_not_asked_id_by_id(self):
        bot = FakeBot(fail=ConnectionError("refused"))
        broker = _broker(bot)
        with pytest.raises(ConnectionError):
            await broker.get_messages(list(range(1, 65)))
        assert set(bot.batches) == {tuple(range(1, 65))}
